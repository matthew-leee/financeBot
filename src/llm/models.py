"""Typed models for the Wave 4 cost-bounded hybrid System 2 router.

``SPEC-W4-01`` owns these foundation types.  All monetary rates are
``Decimal`` (never ``float``), all datetimes are timezone-aware UTC, and
every frozen dataclass validates strictly in ``__post_init__`` so an
invalid price, timestamp, or token count can never enter the router,
clients, or budget ledger unchecked.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

Role = Literal[
    "digestor", "sentiment", "curator", "strategist",
    "pm_forecaster", "pm_rule_auditor",
]
Provider = Literal["openrouter", "antigravity"]
Tier = Literal["A", "B"]

_VALID_ROLES = (
    "digestor", "sentiment", "curator", "strategist",
    "pm_forecaster", "pm_rule_auditor",
)
_VALID_PROVIDERS = ("openrouter", "antigravity")
_VALID_TIERS = ("A", "B")


# ---------------------------------------------------------------------------
# Typed exception hierarchy
# ---------------------------------------------------------------------------
# Ordering matters: ``ProviderError`` and ``OpenRouterError`` both derive
# from ``LLMError`` and are defined before ``RateLimitedError`` so that
# ``RateLimitedError(OpenRouterError, ProviderError)`` has a clean C3 MRO
# and is caught by callers handling either parent.


class LLMError(RuntimeError):
    """Base class for all LLM router/client failures."""


class ProviderError(LLMError):
    """A provider (OpenRouter or AGY CLI) failure."""

    def __init__(
        self,
        *args: Any,
        status_code: int | None = None,
        retryable: bool = True,
        fallback_eligible: bool | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args)
        self.status_code = status_code
        self.retryable = retryable
        self.fallback_eligible = (
            bool(retryable) if fallback_eligible is None else bool(fallback_eligible)
        )


class OpenRouterError(LLMError):
    """An OpenRouter transport/configuration failure."""

    def __init__(
        self,
        *args: Any,
        status_code: int | None = None,
        retryable: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args)
        self.status_code = status_code
        self.retryable = retryable


class RateLimitedError(OpenRouterError, ProviderError):
    """HTTP 429 / quota rate limit. Carries the Retry-After hint if any."""

    def __init__(
        self,
        *args: Any,
        status_code: int | None = 429,
        retryable: bool = True,
        retry_after_seconds: float | None = None,
        **kwargs: Any,
    ) -> None:
        # Call the next class in the MRO (OpenRouterError.__init__) for the
        # message, then set all three attributes explicitly so the diamond
        # never leaves a stale default on any parent.
        super().__init__(*args)
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class AgyClientError(ProviderError):
    """The antigravity (``agy``) headless CLI failed. Retryable by default
    so ``LLMService`` falls back to OpenRouter on Tier-B routes."""

    def __init__(
        self,
        *args: Any,
        status_code: int | None = None,
        retryable: bool = True,
        malformed_model_output: bool = False,
        raw_content: str = "",
        usage: Usage | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            *args,
            status_code=status_code,
            retryable=retryable,
            **kwargs,
        )
        if not isinstance(malformed_model_output, bool):
            raise ValueError("malformed_model_output must be bool")
        if not isinstance(raw_content, str):
            raise ValueError("raw_content must be str")
        if usage is not None and not isinstance(usage, Usage):
            raise ValueError("usage must be a Usage or None")
        self.malformed_model_output = malformed_model_output
        self.raw_content = raw_content
        self.usage = usage


class BudgetExceededError(LLMError):
    """OpenRouter returned HTTP 402 / the daily budget is exhausted."""


class SchemaValidationError(LLMError):
    """A model output failed strict JSON-schema validation."""


class RouteConfigError(ValueError):
    """Router/catalog configuration is invalid (fail closed at load)."""


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _require_decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise RouteConfigError(
            f"{field_name} must be Decimal (got {type(value).__name__})"
        )
    if not value.is_finite():
        raise RouteConfigError(f"{field_name} must be finite (got {value!r})")
    if value < 0:
        raise RouteConfigError(f"{field_name} must be >= 0 (got {value!r})")
    return value


def _require_utc_datetime(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise RouteConfigError(
            f"{field_name} must be a datetime (got {type(value).__name__})"
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise RouteConfigError(f"{field_name} must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise RouteConfigError(f"{field_name} must be UTC (got {value!r})")
    return value


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RouteConfigError(f"{field_name} must be a non-empty string")
    return value


def _require_int(value: Any, field_name: str, exc: type[Exception]) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise exc(f"{field_name} must be an int (got {type(value).__name__})")
    return value


def _require_non_negative_int(value: Any, field_name: str) -> int:
    _require_int(value, field_name, ValueError)
    if value < 0:  # type: ignore[operator]
        raise ValueError(f"{field_name} must be >= 0 (got {value!r})")
    return value  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Frozen dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    provider: Provider
    tier: Tier
    price_in_per_m: Decimal
    price_out_per_m: Decimal
    price_cache_read_per_m: Decimal
    price_cache_write_per_m: Decimal
    context_window: int
    supports_structured_outputs: bool
    supports_logprobs: bool
    supports_reasoning_effort: bool
    verified_at: datetime
    source: str
    canonical_aliases: tuple[str, ...] = ()
    cli_model_arg: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.model_id, "model_id")
        if self.provider not in _VALID_PROVIDERS:
            raise RouteConfigError(f"provider must be one of {_VALID_PROVIDERS}")
        if self.tier not in _VALID_TIERS:
            raise RouteConfigError(f"tier must be one of {_VALID_TIERS}")
        _require_decimal(self.price_in_per_m, "price_in_per_m")
        _require_decimal(self.price_out_per_m, "price_out_per_m")
        _require_decimal(self.price_cache_read_per_m, "price_cache_read_per_m")
        _require_decimal(self.price_cache_write_per_m, "price_cache_write_per_m")
        _require_int(self.context_window, "context_window", RouteConfigError)
        if self.context_window <= 0:
            raise RouteConfigError("context_window must be > 0")
        for name in (
            "supports_structured_outputs",
            "supports_logprobs",
            "supports_reasoning_effort",
        ):
            if not isinstance(getattr(self, name), bool):
                raise RouteConfigError(f"{name} must be bool")
        _require_utc_datetime(self.verified_at, "verified_at")
        _require_non_empty_str(self.source, "source")
        if isinstance(self.canonical_aliases, list):
            object.__setattr__(
                self, "canonical_aliases", tuple(self.canonical_aliases)
            )
        if not isinstance(self.canonical_aliases, tuple):
            raise RouteConfigError("canonical_aliases must be a tuple of str")
        for alias in self.canonical_aliases:
            if not isinstance(alias, str) or not alias:
                raise RouteConfigError("canonical_aliases entries must be str")
        if self.cli_model_arg is not None:
            _require_non_empty_str(self.cli_model_arg, "cli_model_arg")


@dataclass(frozen=True)
class RoleRoute:
    role: Role
    tier: Tier
    primary: ModelSpec
    fallbacks: tuple[ModelSpec, ...]
    max_output_tokens: int
    temperature: float
    require_structured: bool = True
    require_logprobs: bool = False
    reasoning_effort: str | None = None
    daily_call_cap: int | None = None

    def __post_init__(self) -> None:
        if self.role not in _VALID_ROLES:
            raise RouteConfigError(f"role must be one of {_VALID_ROLES}")
        if self.tier not in _VALID_TIERS:
            raise RouteConfigError(f"tier must be one of {_VALID_TIERS}")
        if not isinstance(self.primary, ModelSpec):
            raise RouteConfigError("primary must be a ModelSpec")
        if isinstance(self.fallbacks, list):
            object.__setattr__(self, "fallbacks", tuple(self.fallbacks))
        if not isinstance(self.fallbacks, tuple):
            raise RouteConfigError("fallbacks must be a tuple of ModelSpec")
        for spec in self.fallbacks:
            if not isinstance(spec, ModelSpec):
                raise RouteConfigError("fallbacks must be ModelSpec instances")
        _require_int(self.max_output_tokens, "max_output_tokens", RouteConfigError)
        if self.max_output_tokens <= 0:
            raise RouteConfigError("max_output_tokens must be > 0")
        if isinstance(self.temperature, bool) or not isinstance(
            self.temperature, (int, float)
        ):
            raise RouteConfigError("temperature must be numeric")
        if not math.isfinite(float(self.temperature)) or float(self.temperature) < 0:
            raise RouteConfigError("temperature must be finite and >= 0")
        for name in ("require_structured", "require_logprobs"):
            if not isinstance(getattr(self, name), bool):
                raise RouteConfigError(f"{name} must be bool")
        if self.reasoning_effort is not None:
            _require_non_empty_str(self.reasoning_effort, "reasoning_effort")
        if self.daily_call_cap is not None:
            _require_int(self.daily_call_cap, "daily_call_cap", RouteConfigError)
            if self.daily_call_cap <= 0:
                raise RouteConfigError("daily_call_cap must be > 0")


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    provider_cost_usd: Decimal | None = None

    def __post_init__(self) -> None:
        _require_non_negative_int(self.prompt_tokens, "prompt_tokens")
        _require_non_negative_int(self.completion_tokens, "completion_tokens")
        _require_non_negative_int(self.cached_tokens, "cached_tokens")
        _require_non_negative_int(self.cache_write_tokens, "cache_write_tokens")
        _require_non_negative_int(self.reasoning_tokens, "reasoning_tokens")
        if self.cached_tokens > self.prompt_tokens:
            raise ValueError(
                f"cached_tokens ({self.cached_tokens}) must be <= "
                f"prompt_tokens ({self.prompt_tokens})"
            )
        if self.provider_cost_usd is not None:
            if isinstance(self.provider_cost_usd, bool) or not isinstance(
                self.provider_cost_usd, Decimal
            ):
                raise ValueError(
                    "provider_cost_usd must be Decimal or None "
                    f"(got {type(self.provider_cost_usd).__name__})"
                )
            if not self.provider_cost_usd.is_finite():
                raise ValueError("provider_cost_usd must be finite")
            if self.provider_cost_usd < 0:
                raise ValueError("provider_cost_usd must be >= 0")


@dataclass(frozen=True)
class ChatRequest:
    model_id: str
    messages: tuple[dict, ...]
    max_tokens: int
    temperature: float
    response_format: dict | None
    json_schema: dict | None
    logprobs: bool
    cache_control: tuple[int, ...]
    idempotency_key: str
    reasoning_effort: str | None = None
    timeout_seconds: float = 90.0

    def __post_init__(self) -> None:
        _require_non_empty_str(self.model_id, "model_id")
        if isinstance(self.messages, list):
            object.__setattr__(self, "messages", tuple(self.messages))
        if not isinstance(self.messages, tuple):
            raise ValueError("messages must be a tuple of dict")
        if len(self.messages) == 0:
            raise ValueError("messages must be non-empty")
        for msg in self.messages:
            if not isinstance(msg, dict):
                raise ValueError("each message must be a dict")
        _require_int(self.max_tokens, "max_tokens", ValueError)
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be > 0")
        if isinstance(self.temperature, bool) or not isinstance(
            self.temperature, (int, float)
        ):
            raise ValueError("temperature must be numeric")
        if not math.isfinite(float(self.temperature)) or float(self.temperature) < 0:
            raise ValueError("temperature must be finite and >= 0")
        if self.response_format is not None and not isinstance(
            self.response_format, dict
        ):
            raise ValueError("response_format must be a dict or None")
        if self.json_schema is not None and not isinstance(self.json_schema, dict):
            raise ValueError("json_schema must be a dict or None")
        if not isinstance(self.logprobs, bool):
            raise ValueError("logprobs must be bool")
        if isinstance(self.cache_control, list):
            object.__setattr__(self, "cache_control", tuple(self.cache_control))
        if not isinstance(self.cache_control, tuple):
            raise ValueError("cache_control must be a tuple of int")
        for idx in self.cache_control:
            if isinstance(idx, bool) or not isinstance(idx, int):
                raise ValueError("cache_control entries must be int")
            if idx < 0:
                raise ValueError("cache_control entries must be >= 0")
        _require_non_empty_str(self.idempotency_key, "idempotency_key")
        if self.reasoning_effort is not None:
            _require_non_empty_str(self.reasoning_effort, "reasoning_effort")
        if isinstance(self.timeout_seconds, bool) or not isinstance(
            self.timeout_seconds, (int, float)
        ):
            raise ValueError("timeout_seconds must be numeric")
        if not math.isfinite(float(self.timeout_seconds)) or float(
            self.timeout_seconds
        ) <= 0:
            raise ValueError("timeout_seconds must be finite and > 0")


@dataclass(frozen=True)
class ChatResponse:
    model_id: str
    requested_model_id: str
    provider: Provider
    content: str
    usage: Usage
    latency_ms: int
    raw: dict
    logprobs: tuple | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.model_id, "model_id")
        _require_non_empty_str(self.requested_model_id, "requested_model_id")
        if self.provider not in _VALID_PROVIDERS:
            raise ValueError(f"provider must be one of {_VALID_PROVIDERS}")
        if not isinstance(self.content, str):
            raise ValueError("content must be a string")
        if not isinstance(self.usage, Usage):
            raise ValueError("usage must be a Usage")
        _require_non_negative_int(self.latency_ms, "latency_ms")
        if not isinstance(self.raw, dict):
            raise ValueError("raw must be a dict")
        if self.logprobs is not None and not isinstance(self.logprobs, tuple):
            raise ValueError("logprobs must be a tuple or None")


@dataclass(frozen=True)
class RenderedPrompt:
    role: Role
    template_id: str
    template_version: str
    schema_id: str
    schema_version: str
    messages: tuple[dict, ...]
    json_schema: dict
    response_format: dict
    cache_control: tuple[int, ...]
    prefix_hash: str
    prompt_hash: str

    def __post_init__(self) -> None:
        if self.role not in _VALID_ROLES:
            raise ValueError(f"role must be one of {_VALID_ROLES}")
        _require_non_empty_str(self.template_id, "template_id")
        _require_non_empty_str(self.template_version, "template_version")
        _require_non_empty_str(self.schema_id, "schema_id")
        _require_non_empty_str(self.schema_version, "schema_version")
        if isinstance(self.messages, list):
            object.__setattr__(self, "messages", tuple(self.messages))
        if not isinstance(self.messages, tuple) or len(self.messages) == 0:
            raise ValueError("messages must be a non-empty tuple of dict")
        for msg in self.messages:
            if not isinstance(msg, dict):
                raise ValueError("each message must be a dict")
        if not isinstance(self.json_schema, dict):
            raise ValueError("json_schema must be a dict")
        if not isinstance(self.response_format, dict):
            raise ValueError("response_format must be a dict")
        if isinstance(self.cache_control, list):
            object.__setattr__(self, "cache_control", tuple(self.cache_control))
        if not isinstance(self.cache_control, tuple):
            raise ValueError("cache_control must be a tuple of int")
        for idx in self.cache_control:
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
                raise ValueError("cache_control entries must be non-negative int")
        _require_non_empty_str(self.prefix_hash, "prefix_hash")
        _require_non_empty_str(self.prompt_hash, "prompt_hash")


__all__ = [
    "Role",
    "Provider",
    "Tier",
    "LLMError",
    "OpenRouterError",
    "AgyClientError",
    "RateLimitedError",
    "BudgetExceededError",
    "ProviderError",
    "SchemaValidationError",
    "RouteConfigError",
    "ModelSpec",
    "RoleRoute",
    "Usage",
    "ChatRequest",
    "ChatResponse",
    "RenderedPrompt",
]
