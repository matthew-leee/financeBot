"""Strict OpenRouter client (``SPEC-W4-01``).

Stdlib ``urllib.request`` is the default transport; tests inject a fake
``transport`` / ``clock`` / ``sleeper`` so the suite is 100% offline.
Secrets are resolved from the environment only and are scrubbed from
every error message before it escapes :meth:`OpenRouterClient.chat`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from src.llm.models import (
    BudgetExceededError,
    ChatRequest,
    ChatResponse,
    OpenRouterError,
    ProviderError,
    RateLimitedError,
    Usage,
)

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"


def _config_value(name: str, fallback: Any) -> Any:
    try:
        import config  # type: ignore[import-not-found]

        return getattr(config, name, fallback)
    except Exception:
        return fallback


def _reject_duplicate_keys(pairs: list) -> dict:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r} in output")
        obj[key] = val
    return obj


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


def resolve_openrouter_api_key(
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the API key: ``OPENROUTER_API_KEY`` then ``config.LLM_API_KEY_ENV``.

    Fails closed with :class:`OpenRouterError` when neither is non-empty.
    The key value never appears in the exception or in logs.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    primary = source.get("OPENROUTER_API_KEY")
    if isinstance(primary, str) and primary.strip():
        return primary.strip()
    raw_fallback_name = _config_value("LLM_API_KEY_ENV", "OPENAI_API_KEY")
    if not isinstance(raw_fallback_name, str) or not raw_fallback_name.strip():
        raise OpenRouterError(
            "OpenRouter API key not configured: fallback environment variable "
            "name LLM_API_KEY_ENV is blank or invalid"
        )
    fallback_env_name = raw_fallback_name.strip()
    fallback = source.get(fallback_env_name)
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    raise OpenRouterError(
        "OpenRouter API key not configured: set OPENROUTER_API_KEY "
        "(preferred) or the configured fallback environment variable"
    )


def compute_idempotency_key(
    role: str,
    payload: Mapping[str, Any] | None = None,
    *,
    req_payload: Mapping[str, Any] | None = None,
) -> str:
    """Deterministic SHA-256 hex digest of ``(role, payload)``."""
    effective = payload if payload is not None else req_payload
    if effective is None:
        effective = {}
    canonical = json.dumps(
        {"role": role, "payload": effective},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _clock_seconds(value: Any) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, bool):
        raise TypeError("clock must not return bool")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError("clock returned non-finite time")
        return float(value)
    raise TypeError(f"clock must return datetime or number (got {type(value).__name__})")


def _parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    if not headers:
        return None
    raw: Any = None
    for key, val in headers.items():
        if str(key).lower() == "retry-after":
            raw = val
            break
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return None  # HTTP-date form: not numeric, ignore per spec.
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _default_transport(
    url: str,
    headers: Mapping[str, str],
    body: str,
    timeout: float,
) -> tuple[int, Mapping[str, str], str]:
    data = body.encode("utf-8") if isinstance(body, str) else body
    request = urllib.request.Request(
        url, data=data, headers=dict(headers), method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310
            text = resp.read().decode("utf-8", errors="replace")
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
            return int(resp.getcode()), resp_headers, text
    except urllib.error.HTTPError as exc:
        # An HTTP error status is a response, not a transport failure:
        # hand it to the retry classifier uniformly.
        try:
            text = exc.read().decode("utf-8", errors="replace")
        except Exception:
            text = ""
        resp_headers = (
            {str(k): str(v) for k, v in exc.headers.items()} if exc.headers else {}
        )
        return int(exc.code), resp_headers, text


_TRANSIENT_EXCEPTIONS: tuple[type[Exception], ...] = (
    TimeoutError,
    ConnectionError,
    OSError,
    urllib.error.URLError,
)


class OpenRouterClient:
    """OpenRouter chat-completions client with bounded deterministic retries."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        transport: Callable[..., tuple[int, Mapping[str, str], str]] | None = None,
        clock: Callable[[], Any] | None = None,
        sleeper: Callable[[float], None] | None = None,
        max_retries: int = 2,
        timeout_seconds: float = 90.0,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int):
            raise ValueError("max_retries must be an int")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if isinstance(timeout_seconds, bool) or not isinstance(
            timeout_seconds, (int, float)
        ):
            raise ValueError("timeout_seconds must be numeric")
        if not math.isfinite(float(timeout_seconds)) or float(timeout_seconds) <= 0:
            raise ValueError("timeout_seconds must be finite and > 0")
        if api_key is not None and not isinstance(api_key, str):
            raise ValueError("api_key must be a string or None")
        self._api_key = api_key
        self._base_url = (
            str(base_url).rstrip("/")
            if base_url is not None
            else str(_config_value("LLM_BASE_URL", _DEFAULT_BASE_URL)).rstrip("/")
        )
        if not self._base_url.startswith("https://"):
            raise ValueError("base_url must use https:// to protect the bearer token")
        self._transport = transport or _default_transport
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._max_retries = max_retries
        self._timeout_seconds = float(timeout_seconds)

    # -- public surface ----------------------------------------------------
    @property
    def max_retries(self) -> int:
        return self._max_retries

    @property
    def sleeper(self) -> Callable[[float], None]:
        return self._sleeper

    def _effective_max_retries(self, max_retries: int | None) -> int:
        if max_retries is None:
            return self._max_retries
        if isinstance(max_retries, bool) or not isinstance(max_retries, int):
            raise ValueError("max_retries must be an int or None")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        return max_retries

    # -- secret scrubbing -------------------------------------------------
    def _scrub(self, text: str, key: str | None) -> str:
        if key and text:
            return text.replace(key, "[REDACTED]")
        return text

    def _resolve_key(self) -> str:
        if self._api_key is not None and self._api_key.strip():
            return self._api_key.strip()
        return resolve_openrouter_api_key()

    # -- payload ----------------------------------------------------------
    @staticmethod
    def _apply_cache_control(messages: list[dict], indices: tuple[int, ...]) -> None:
        for idx in indices:
            if idx < 0 or idx >= len(messages):
                raise OpenRouterError(
                    f"cache_control index {idx} out of range for {len(messages)} message(s)",
                    retryable=False,
                )
            msg = messages[idx]
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = [
                    {
                        "type": "text",
                        "text": content,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
            elif isinstance(content, list):
                new_blocks: list[Any] = []
                for block in content:
                    if isinstance(block, dict):
                        copied = dict(block)
                        copied["cache_control"] = {"type": "ephemeral"}
                        new_blocks.append(copied)
                    else:
                        new_blocks.append(block)
                msg["content"] = new_blocks
            else:
                msg["cache_control"] = {"type": "ephemeral"}

    def _build_payload(self, req: ChatRequest) -> dict[str, Any]:
        # Deep-copy messages so cache_control injection never mutates the
        # caller's dicts.
        messages = json.loads(json.dumps(req.messages, default=str))
        self._apply_cache_control(messages, req.cache_control)
        payload: dict[str, Any] = {
            "model": req.model_id,
            "messages": messages,
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
            "usage": {"include": True},
        }
        if req.response_format is not None:
            payload["response_format"] = req.response_format
        if req.reasoning_effort is not None:
            payload["reasoning"] = {"effort": req.reasoning_effort}
            payload["reasoning_effort"] = req.reasoning_effort
        if req.logprobs:
            payload["logprobs"] = True
        return payload

    # -- response validation ----------------------------------------------
    def _parse_success(
        self,
        status: int,
        body_text: str,
        req: ChatRequest,
        allowed_model_aliases: tuple[str, ...],
        latency_ms: int,
        key: str,
    ) -> ChatResponse:
        try:
            if not body_text:
                data = None
            else:
                data = json.loads(
                    body_text,
                    object_pairs_hook=_reject_duplicate_keys,
                    parse_float=Decimal,
                    parse_constant=_reject_constant,
                )
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            raise ProviderError(
                self._scrub(f"OpenRouter returned non-JSON body (status {status})", key),
                status_code=status,
                retryable=False,
            ) from None
        if not isinstance(data, dict):
            raise ProviderError(
                self._scrub(f"OpenRouter returned non-object JSON (status {status})", key),
                status_code=status,
                retryable=False,
            )
        # Alias-safe model echo.
        echoed = data.get("model")
        allowed = {req.model_id, *allowed_model_aliases}
        if not isinstance(echoed, str) or echoed not in allowed:
            raise ProviderError(
                self._scrub(
                    f"OpenRouter model echo {echoed!r} does not match requested "
                    f"model or declared aliases (status {status})",
                    key,
                ),
                status_code=status,
                retryable=False,
            )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderError(
                self._scrub("OpenRouter response has no choices", key),
                status_code=status,
                retryable=False,
            )
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderError(
                self._scrub("OpenRouter choice is not an object", key),
                status_code=status,
                retryable=False,
            )
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ProviderError(
                self._scrub("OpenRouter choice has no message object", key),
                status_code=status,
                retryable=False,
            )
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            # SPEC-W7-06i: empty HTTP 200 content (e.g., reasoning-token
            # exhaustion on Gemini or transient upstream empty reply) must NOT
            # retry the same model (retryable=False), but MUST allow the router
            # to fall back to the next candidate model (fallback_eligible=True).
            raise ProviderError(
                self._scrub("OpenRouter returned empty content", key),
                status_code=status,
                retryable=False,
                fallback_eligible=(status == 200),
            )
        usage_raw = data.get("usage")
        if not isinstance(usage_raw, dict):
            raise ProviderError(
                self._scrub("OpenRouter response missing mandatory usage object", key),
                status_code=status,
                retryable=False,
            )
        usage = self._parse_usage(usage_raw, status, key)
        logprobs_val = choice.get("logprobs", message.get("logprobs"))
        logprobs: tuple | None
        if logprobs_val is None:
            logprobs = None
        elif isinstance(logprobs_val, tuple):
            logprobs = logprobs_val
        else:
            logprobs = (logprobs_val,)
        return ChatResponse(
            model_id=echoed,
            requested_model_id=req.model_id,
            provider="openrouter",
            content=content,
            usage=usage,
            latency_ms=latency_ms,
            raw=data,
            logprobs=logprobs,
        )

    def _parse_usage(
        self, usage_raw: dict, status: int, key: str
    ) -> Usage:
        def _int_field(value: Any, name: str) -> int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ProviderError(
                    self._scrub(f"OpenRouter usage.{name} must be an integer", key),
                    status_code=status,
                    retryable=False,
                )
            if value < 0:
                raise ProviderError(
                    self._scrub(f"OpenRouter usage.{name} must be >= 0", key),
                    status_code=status,
                    retryable=False,
                )
            return value

        if "prompt_tokens" not in usage_raw or "completion_tokens" not in usage_raw:
            raise ProviderError(
                self._scrub(
                    "OpenRouter usage missing prompt_tokens/completion_tokens", key
                ),
                status_code=status,
                retryable=False,
            )
        prompt_tokens = _int_field(usage_raw["prompt_tokens"], "prompt_tokens")
        completion_tokens = _int_field(
            usage_raw["completion_tokens"], "completion_tokens"
        )
        prompt_details = usage_raw.get("prompt_tokens_details", {})
        if prompt_details is None:
            prompt_details = {}
        if not isinstance(prompt_details, dict):
            raise ProviderError(
                self._scrub("OpenRouter usage.prompt_tokens_details must be an object", key),
                status_code=status,
                retryable=False,
            )
        completion_details = usage_raw.get("completion_tokens_details", {})
        if completion_details is None:
            completion_details = {}
        if not isinstance(completion_details, dict):
            raise ProviderError(
                self._scrub(
                    "OpenRouter usage.completion_tokens_details must be an object", key
                ),
                status_code=status,
                retryable=False,
            )
        cached = _int_field(prompt_details.get("cached_tokens", 0), "cached_tokens")
        cache_write = _int_field(
            prompt_details.get("cache_write_tokens", 0), "cache_write_tokens"
        )
        reasoning = _int_field(
            completion_details.get("reasoning_tokens", 0), "reasoning_tokens"
        )
        cost: Decimal | None = None
        if usage_raw.get("cost") is not None:
            raw_cost = usage_raw["cost"]
            if isinstance(raw_cost, bool):
                raise ProviderError(
                    self._scrub("OpenRouter usage.cost must be numeric", key),
                    status_code=status,
                    retryable=False,
                )
            try:
                if isinstance(raw_cost, Decimal):
                    cost = raw_cost
                elif isinstance(raw_cost, int):
                    cost = Decimal(raw_cost)
                elif isinstance(raw_cost, float):
                    if not math.isfinite(raw_cost):
                        raise ProviderError(
                            self._scrub(
                                "OpenRouter usage.cost must be finite >= 0", key
                            ),
                            status_code=status,
                            retryable=False,
                        )
                    cost = Decimal(str(raw_cost))
                elif isinstance(raw_cost, str):
                    cost = Decimal(raw_cost.strip())
                else:
                    raise ProviderError(
                        self._scrub("OpenRouter usage.cost must be numeric", key),
                        status_code=status,
                        retryable=False,
                    )
            except (InvalidOperation, ValueError):
                raise ProviderError(
                    self._scrub("OpenRouter usage.cost must be numeric", key),
                    status_code=status,
                    retryable=False,
                ) from None
            if not cost.is_finite() or cost < 0 or cost.adjusted() > 6:
                raise ProviderError(
                    self._scrub(
                        "OpenRouter usage.cost must be finite >= 0 with sane exponent",
                        key,
                    ),
                    status_code=status,
                    retryable=False,
                )
        try:
            return Usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached_tokens=cached,
                cache_write_tokens=cache_write,
                reasoning_tokens=reasoning,
                provider_cost_usd=cost,
            )
        except ValueError as exc:
            raise ProviderError(
                self._scrub(f"OpenRouter usage invalid: {exc}", key),
                status_code=status,
                retryable=False,
            ) from None

    # -- main entry ---------------------------------------------------------
    def chat(
        self,
        req: ChatRequest,
        *,
        allowed_model_aliases: tuple[str, ...] = (),
        max_retries: int | None = None,
    ) -> ChatResponse:
        effective_max_retries = self._effective_max_retries(max_retries)
        try:
            return self._chat_impl(
                req,
                allowed_model_aliases=allowed_model_aliases,
                max_retries=effective_max_retries,
            )
        except (BudgetExceededError, ProviderError, OpenRouterError) as _propagate:
            _propagate.__context__ = None  # type: ignore[attr-defined]
            _propagate.__cause__ = None  # type: ignore[attr-defined]
            raise

    def _chat_impl(
        self,
        req: ChatRequest,
        *,
        allowed_model_aliases: tuple[str, ...] = (),
        max_retries: int | None = None,
    ) -> ChatResponse:
        effective_max_retries = self._effective_max_retries(max_retries)
        key: str | None = None
        try:
            key = self._resolve_key()
            url = f"{self._base_url}/chat/completions"
            headers = {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Idempotency-Key": req.idempotency_key,
            }
            payload = self._build_payload(req)
            body = json.dumps(payload, ensure_ascii=False)
            deadline_budget = float(req.timeout_seconds or self._timeout_seconds)

            start = _clock_seconds(self._clock())
            deadline = start + deadline_budget
            attempt = 0
            last_error: Exception | None = None

            while True:
                now = _clock_seconds(self._clock())
                remaining = deadline - now
                if attempt > 0 and remaining <= 0:
                    break
                transport_timeout = max(remaining, 0.001) if attempt == 0 else max(remaining, 0.001)
                try:
                    status, resp_headers, resp_body = self._transport(
                        url, headers, body, transport_timeout
                    )
                except _TRANSIENT_EXCEPTIONS as exc:
                    last_error = exc
                    if attempt >= effective_max_retries:
                        raise ProviderError(
                            self._scrub(
                                f"OpenRouter transient transport error after "
                                f"{attempt + 1} attempt(s): {type(exc).__name__}",
                                key,
                            ),
                            status_code=None,
                            retryable=True,
                        ) from None
                    delay = min(0.5, 0.05 * (2**attempt))
                    remaining_now = deadline - _clock_seconds(self._clock())
                    if remaining_now <= 0:
                        raise ProviderError(
                            self._scrub(
                                "OpenRouter request exceeded its deadline during retry",
                                key,
                            ),
                            status_code=None,
                            retryable=True,
                        ) from None
                    self._sleeper(min(delay, remaining_now))
                    attempt += 1
                    continue
                except Exception as exc:  # non-transient transport failure
                    last_error = exc
                    raise ProviderError(
                        self._scrub(
                            f"OpenRouter transport error: {type(exc).__name__}",
                            key,
                        ),
                        status_code=None,
                        retryable=False,
                    ) from None

                # --- status classification ---
                if 200 <= status < 300:
                    end = _clock_seconds(self._clock())
                    latency_ms = max(0, int((end - start) * 1000))
                    return self._parse_success(
                        status,
                        resp_body if isinstance(resp_body, str) else str(resp_body),
                        req,
                        tuple(allowed_model_aliases),
                        latency_ms,
                        key,
                    )

                if status == 402:
                    # Budget exhausted: never retry.
                    raise BudgetExceededError(
                        self._scrub(
                            "OpenRouter budget exceeded (HTTP 402)", key
                        )
                    )
                if status in (400, 401, 403):
                    snippet = (
                        self._scrub(resp_body, key)[:500]
                        if isinstance(resp_body, str)
                        else ""
                    )
                    raise ProviderError(
                        f"OpenRouter request rejected (status {status}): {snippet}",
                        status_code=status,
                        retryable=False,
                    )
                if status == 429 or 500 <= status < 600:
                    retry_after = _parse_retry_after(resp_headers)  # type: ignore[arg-type]
                    if attempt >= effective_max_retries:
                        if status == 429:
                            raise RateLimitedError(
                                self._scrub("OpenRouter rate limited (HTTP 429)", key),
                                status_code=429,
                                retryable=True,
                                retry_after_seconds=retry_after,
                            )
                        snippet = (
                            self._scrub(resp_body, key)[:500]
                            if isinstance(resp_body, str)
                            else ""
                        )
                        raise ProviderError(
                            f"OpenRouter server error (status {status}): {snippet}",
                            status_code=status,
                            retryable=True,
                        )
                    # Bounded deterministic delay; honor numeric Retry-After
                    # clamped to the remaining deadline.
                    remaining_now = deadline - _clock_seconds(self._clock())
                    if remaining_now <= 0:
                        if status == 429:
                            raise RateLimitedError(
                                self._scrub("OpenRouter rate limited (HTTP 429)", key),
                                status_code=429,
                                retryable=True,
                                retry_after_seconds=retry_after,
                            )
                        raise ProviderError(
                            self._scrub(
                                f"OpenRouter server error (status {status})", key
                            ),
                            status_code=status,
                            retryable=True,
                        )
                    if retry_after is not None and retry_after > remaining_now:
                        # Retry window beyond the deadline: fail fast as
                        # rate-limited instead of sleeping out the deadline.
                        if status == 429:
                            raise RateLimitedError(
                                self._scrub("OpenRouter rate limited (HTTP 429)", key),
                                status_code=429,
                                retryable=True,
                                retry_after_seconds=retry_after,
                            )
                        snippet = (
                            self._scrub(resp_body, key)[:500]
                            if isinstance(resp_body, str)
                            else ""
                        )
                        raise ProviderError(
                            f"OpenRouter server error (status {status}): {snippet}",
                            status_code=status,
                            retryable=True,
                        )
                    if retry_after is not None:
                        delay = min(retry_after, remaining_now)
                    else:
                        delay = min(0.5, 0.05 * (2**attempt), remaining_now)
                        delay = min(delay, remaining_now)
                    self._sleeper(delay)
                    attempt += 1
                    continue

                # Any other status: fail closed, do not retry.
                snippet = (
                    self._scrub(resp_body, key)[:500]
                    if isinstance(resp_body, str)
                    else ""
                )
                raise ProviderError(
                    f"OpenRouter request failed (status {status}): {snippet}",
                    status_code=status,
                    retryable=False,
                )

            # Deadline exhausted between attempts.
            raise ProviderError(
                self._scrub("OpenRouter request exceeded its deadline", key),
                status_code=None,
                retryable=True,
            )
        except (BudgetExceededError, ProviderError, OpenRouterError):
            raise
        except Exception as exc:  # no untyped exceptions escape chat()
            raise ProviderError(
                self._scrub(f"OpenRouter request failed: {type(exc).__name__}", key),
                status_code=None,
                retryable=False,
            ) from None


__all__ = [
    "resolve_openrouter_api_key",
    "compute_idempotency_key",
    "OpenRouterClient",
]
