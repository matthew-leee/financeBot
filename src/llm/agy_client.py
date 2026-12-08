"""Headless antigravity (``agy``) CLI client (``SPEC-W4-01``).

Invokes the unmodified CLI directly via ``subprocess.run`` in read-only
``plan`` mode with an explicit JSON schema file.  Never wraps ``agy`` in
an HTTP/socket proxy and never reads or extracts credentials.  Tests
inject a fake ``runner`` so no real subprocess is ever spawned.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.llm.models import AgyClientError, ChatRequest, ChatResponse, Usage

logger = logging.getLogger(__name__)

_ENVELOPE_KEYS = ("structured_output", "result", "response", "content", "text", "output", "data")


class _MalformedInnerOutput(Exception):
    """Outer AGY envelope is valid; only the inner model text is invalid."""

    def __init__(
        self,
        raw_content: str,
        usage_hint: tuple[int, int] | None,
    ) -> None:
        self.raw_content = raw_content
        self.usage_hint = usage_hint


def _reject_duplicate_keys(pairs: list) -> dict:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r} in output")
        obj[key] = val
    return obj


def _reject_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token}")


def _dump_result(val: Any) -> str:
    try:
        return json.dumps(val, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, UnicodeEncodeError):
        raise AgyClientError(
            "AGY response contains invalid UTF-8 / lone surrogate", retryable=True
        ) from None


def _validate_decoded_utf8(obj: Any) -> None:
    stack: list[Any] = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError:
                raise AgyClientError(
                    "AGY response contains invalid UTF-8 / lone surrogate",
                    retryable=True,
                ) from None
        elif isinstance(cur, dict):
            stack.extend(cur.keys())
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def _clock_seconds(value: Any) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, bool):
        raise TypeError("clock must not return bool")
    if isinstance(value, (int, float)):
        return float(value)
    raise TypeError(f"clock must return datetime or number (got {type(value).__name__})")


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif text is not None:
                    parts.append(str(text))
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _format_prompt(messages: tuple[dict, ...]) -> str:
    lines: list[str] = []
    for msg in messages:
        role = msg.get("role", "user") if isinstance(msg, dict) else "user"
        content = msg.get("content", "") if isinstance(msg, dict) else str(msg)
        lines.append(f"{role}: {_message_text(content)}")
    return "\n\n".join(lines)


class AgyClient:
    """Antigravity CLI client.

    ``runner`` mimics ``subprocess.run``: it is called as
    ``runner(cmd, capture_output=True, text=True, timeout=<seconds>)``
    and must return an object with ``returncode`` / ``stdout`` /
    ``stderr`` attributes (a ``(returncode, stdout, stderr)`` tuple is
    also accepted for test doubles).
    """

    def __init__(
        self,
        *,
        agy_bin: str | None = None,
        runner: Callable[..., Any] | None = None,
        clock: Callable[[], Any] | None = None,
        timeout_seconds: int = 180,
    ) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
            raise ValueError("timeout_seconds must be an int")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        if agy_bin is not None and not isinstance(agy_bin, str):
            raise ValueError("agy_bin must be a string or None")
        self._agy_bin = agy_bin or "agy"
        self._runner = runner or subprocess.run
        self._uses_default_runner = runner is None
        self._clock = clock or time.monotonic
        self._timeout_seconds = timeout_seconds

    def _resolve_and_check_executable(self) -> str:
        """Resolve the agy binary and fail fast when missing/non-executable."""
        if os.sep in self._agy_bin or "/" in self._agy_bin:
            if not os.path.exists(self._agy_bin):
                raise AgyClientError(f"agy binary not found: {self._agy_bin}", retryable=True)
            if not (os.path.isfile(self._agy_bin) and os.access(self._agy_bin, os.X_OK)):
                raise AgyClientError(f"agy binary not executable: {self._agy_bin}", retryable=True)
            return self._agy_bin
        resolved = shutil.which(self._agy_bin)
        if not resolved:
            raise AgyClientError(f"agy binary not found: {self._agy_bin}", retryable=True)
        if not (os.path.isfile(resolved) and os.access(resolved, os.X_OK)):
            raise AgyClientError(f"agy binary not executable: {resolved}", retryable=True)
        return resolved

    def chat(
        self,
        req: ChatRequest,
        *,
        cli_model_arg: str | None = None,
        allowed_model_aliases: tuple[str, ...] = (),
    ) -> ChatResponse:
        start = _clock_seconds(self._clock())
        if req.json_schema is None:
            raise AgyClientError(
                "agy request requires a json_schema", retryable=False
            )
        if cli_model_arg:
            model_arg = cli_model_arg
        elif "/" in req.model_id:
            model_arg = req.model_id.split("/")[-1]
        else:
            model_arg = req.model_id
        prompt_text = _format_prompt(req.messages)

        # Fast-check (default runner only) before any temp file/subprocess.
        if self._uses_default_runner:
            agy_executable = self._resolve_and_check_executable()
        else:
            agy_executable = self._agy_bin

        with tempfile.TemporaryDirectory() as tmpdir:
            schema_path = str(Path(tmpdir) / "schema.json")
            try:
                with open(schema_path, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(req.json_schema, sort_keys=True))
            except Exception as exc:
                raise AgyClientError(
                    f"failed to write agy schema file: {type(exc).__name__}",
                    retryable=False,
                ) from exc
            cmd = [
                agy_executable,
                "-p",
                prompt_text,
                "--model",
                model_arg,
                "--mode",
                "plan",
                "--output-format",
                "json",
                "--json-schema",
                schema_path,
                "--disable-slash-commands",
                "--print-timeout",
                f"{self._timeout_seconds}s",
            ]
            try:
                result = self._runner(
                    cmd, capture_output=True, text=True, timeout=self._timeout_seconds
                )
            except FileNotFoundError as exc:
                raise AgyClientError(
                    f"agy binary not found: {self._agy_bin}", retryable=True
                ) from exc
            except PermissionError as exc:
                raise AgyClientError(
                    f"agy binary not executable: {self._agy_bin}", retryable=True
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise AgyClientError(
                    f"agy timed out after {self._timeout_seconds}s", retryable=True
                ) from exc
            except AgyClientError:
                raise
            except Exception as exc:
                raise AgyClientError(
                    f"agy invocation failed: {type(exc).__name__}", retryable=True
                ) from exc
            # Normalize runner result (object or tuple).
            if isinstance(result, tuple) and len(result) == 3:
                returncode, stdout, stderr = result
            else:
                returncode = getattr(result, "returncode", 0)
                stdout = getattr(result, "stdout", "")
                stderr = getattr(result, "stderr", "")
            if returncode != 0:
                detail = str(stderr or stdout or "").strip()[:500]
                raise AgyClientError(
                    f"agy exited with code {returncode}: {detail}", retryable=True
                )
            try:
                content, raw, usage_hint = self._parse_stdout(stdout)
            except _MalformedInnerOutput as malformed:
                try:
                    usage, _ = self._build_usage(
                        prompt_text,
                        malformed.raw_content,
                        malformed.usage_hint,
                    )
                except AgyClientError:
                    usage = Usage(
                        prompt_tokens=0,
                        completion_tokens=0,
                        provider_cost_usd=Decimal("0"),
                    )
                raise AgyClientError(
                    "agy result string must be strict JSON",
                    retryable=True,
                    malformed_model_output=True,
                    raw_content=malformed.raw_content,
                    usage=usage,
                ) from None
            end = _clock_seconds(self._clock())
            latency_ms = max(0, int((end - start) * 1000))
            usage, estimated = self._build_usage(
                prompt_text,
                content,
                usage_hint,
            )
            # Label whether token counts were estimated (never pretend).
            raw_out = dict(raw) if isinstance(raw, dict) else {"value": raw}
            raw_out["usage_estimated"] = estimated
            return ChatResponse(
                model_id=req.model_id,
                requested_model_id=req.model_id,
                provider="antigravity",
                content=content,
                usage=usage,
                latency_ms=latency_ms,
                raw=raw_out,
            )

    @staticmethod
    def _build_usage(
        prompt_text: str,
        content: str,
        usage_hint: tuple[int, int] | None,
    ) -> tuple[Usage, bool]:
        """Build a valid ``Usage`` from the outer hint or a byte estimate."""
        estimated = usage_hint is None
        if not estimated:
            prompt_tokens, completion_tokens = usage_hint  # type: ignore[misc]
            try:
                content.encode("utf-8")
            except UnicodeEncodeError:
                raise AgyClientError(
                    "AGY response contains invalid UTF-8 / lone surrogate",
                    retryable=True,
                ) from None
        else:
            try:
                prompt_bytes = prompt_text.encode("utf-8")
                content_bytes = content.encode("utf-8")
            except UnicodeEncodeError:
                raise AgyClientError(
                    "AGY response contains invalid UTF-8 / lone surrogate",
                    retryable=True,
                ) from None
            prompt_tokens = max(1, (len(prompt_bytes) + 3) // 4)
            completion_tokens = max(1, (len(content_bytes) + 3) // 4)
        try:
            usage = Usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                provider_cost_usd=Decimal("0"),
            )
        except ValueError as exc:
            raise AgyClientError(
                f"agy produced invalid usage/response: {exc}", retryable=True
            ) from None
        return usage, estimated

    @staticmethod
    def _parse_stdout(stdout: Any) -> tuple[str, dict, tuple[int, int] | None]:
        if stdout is None:
            raise AgyClientError("agy produced empty output", retryable=True)
        text = stdout if isinstance(stdout, str) else str(stdout)
        stripped = text.strip()
        if not stripped:
            raise AgyClientError("agy produced empty output", retryable=True)
        try:
            parsed = json.loads(
                stripped,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_constant,
            )
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            raise AgyClientError(
                "agy produced malformed JSON output", retryable=True
            ) from None
        if not isinstance(parsed, dict):
            raise AgyClientError(
                "agy produced non-object JSON output", retryable=True
            )
        selected_key = next(
            (key for key in _ENVELOPE_KEYS if key in parsed),
            None,
        )
        for key, value in parsed.items():
            if not isinstance(key, str):
                raise AgyClientError(
                    "agy output keys must be strings", retryable=True
                )
            try:
                key.encode("utf-8")
            except UnicodeEncodeError:
                raise AgyClientError(
                    "AGY response contains invalid UTF-8 / lone surrogate",
                    retryable=True,
                ) from None
            if key == selected_key and isinstance(value, str):
                # Only the one selected top-level result string is deferred
                # to strict inner model-output validation.
                continue
            _validate_decoded_utf8(value)
        # Error envelope checks.
        error_val = parsed.get("error")
        if error_val not in (None, "", False):
            detail = error_val if isinstance(error_val, str) else json.dumps(error_val)
            raise AgyClientError(f"agy error: {detail[:500]}", retryable=True)
        if parsed.get("status") == "error":
            detail = str(parsed.get("message", parsed.get("error", "error")))[:500]
            raise AgyClientError(f"agy error: {detail}", retryable=True)
        if parsed.get("success") is False:
            detail = str(parsed.get("message", parsed.get("error", "failed")))[:500]
            raise AgyClientError(f"agy error: {detail}", retryable=True)

        usage_hint: tuple[int, int] | None = None
        if "usage" not in parsed:
            usage_hint = None
        else:
            usage_obj = parsed.get("usage")
            if not isinstance(usage_obj, dict):
                raise AgyClientError(
                    "agy usage must be an object", retryable=True
                ) from None

            def _hint(value: Any, field_name: str) -> int:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise AgyClientError(
                        f"agy usage.{field_name} must be an integer "
                        f"(got {type(value).__name__})",
                        retryable=True,
                    ) from None
                if value < 0:
                    raise AgyClientError(
                        f"agy usage.{field_name} must be >= 0", retryable=True
                    ) from None
                return value

            if "prompt_tokens" in usage_obj and "completion_tokens" in usage_obj:
                usage_hint = (
                    _hint(usage_obj["prompt_tokens"], "prompt_tokens"),
                    _hint(usage_obj["completion_tokens"], "completion_tokens"),
                )
            elif "input_tokens" in usage_obj and "output_tokens" in usage_obj:
                usage_hint = (
                    _hint(usage_obj["input_tokens"], "input_tokens"),
                    _hint(usage_obj["output_tokens"], "output_tokens"),
                )
            else:
                raise AgyClientError(
                    "agy usage missing prompt_tokens/completion_tokens",
                    retryable=True,
                ) from None

        for key in _ENVELOPE_KEYS:
            if key in parsed:
                val = parsed[key]
                if isinstance(val, dict):
                    try:
                        dumped = _dump_result(val)
                    except AgyClientError:
                        raise _MalformedInnerOutput(repr(val), usage_hint) from None
                    return dumped, parsed, usage_hint
                if isinstance(val, str):
                    inner = val.strip()
                    if not inner:
                        raise _MalformedInnerOutput(val, usage_hint)
                    # Inner string must itself be strict JSON.
                    try:
                        inner_parsed = json.loads(
                            inner,
                            object_pairs_hook=_reject_duplicate_keys,
                            parse_constant=_reject_constant,
                        )
                    except (ValueError, TypeError, OverflowError, RecursionError):
                        raise _MalformedInnerOutput(val, usage_hint) from None
                    try:
                        _validate_decoded_utf8(inner_parsed)
                    except AgyClientError:
                        raise _MalformedInnerOutput(val, usage_hint) from None
                    return val, parsed, usage_hint
                if isinstance(val, (list, int, float, bool)):
                    try:
                        dumped = _dump_result(val)
                    except AgyClientError:
                        raise _MalformedInnerOutput(repr(val), usage_hint) from None
                    return dumped, parsed, usage_hint
                raise AgyClientError(
                    "agy produced unsupported envelope value", retryable=True
                )
        # Direct JSON object matching the schema.
        return stripped, parsed, usage_hint


__all__ = ["AgyClient"]
