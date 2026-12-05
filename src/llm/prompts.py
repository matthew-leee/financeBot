"""Versioned, cache-aware prompt builders and strict JSON validation.

Every builder emits a ``RenderedPrompt`` with a stable system prefix
(``messages[0]``, ``cache_control=(0,)``) followed by deterministically
serialized volatile data (``messages[1]``, ``sort_keys=True``) so the
provider prompt cache can reuse the prefix across calls.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from src.llm.models import (
    ModelSpec,
    RenderedPrompt,
    Role,
    SchemaValidationError,
    Usage,
)

TEMPLATE_VERSION = "1.0.0"
SCHEMA_VERSION = "1.0.0"


# ---------------------------------------------------------------------------
# Schemas (strict: every object closed, explicit required)
# ---------------------------------------------------------------------------

_DIGESTOR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "briefs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "minLength": 1},
                    "summary": {"type": "string", "minLength": 1},
                    "relevance": {"type": "number", "minimum": 0, "maximum": 1},
                    "entities": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                    },
                },
                "required": ["event_id", "summary", "relevance", "entities"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["briefs"],
    "additionalProperties": False,
}

_SENTIMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "minLength": 1},
                    "score": {"type": "number", "minimum": 0, "maximum": 10},
                    "label": {
                        "type": "string",
                        "enum": ["bullish", "neutral", "bearish"],
                    },
                    "rationale": {"type": "string", "minLength": 1},
                },
                "required": ["symbol", "score", "label", "rationale"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["scores"],
    "additionalProperties": False,
}

_CURATOR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "selected": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "minLength": 1},
                    "sector": {"type": "string", "minLength": 1},
                    "rationale": {"type": "string", "minLength": 1},
                },
                "required": ["symbol", "sector", "rationale"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["selected"],
    "additionalProperties": False,
}

_STRATEGIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "symbol": {"type": "string", "minLength": 1},
        "verdict": {
            "type": "string",
            "enum": ["keep", "discard", "uphold", "allow"],
        },
        "rationale": {"type": "string", "minLength": 1},
    },
    "required": ["symbol", "verdict", "rationale"],
    "additionalProperties": False,
}

_SCHEMA_BY_ROLE: dict[str, dict[str, Any]] = {
    "digestor": _DIGESTOR_SCHEMA,
    "sentiment": _SENTIMENT_SCHEMA,
    "curator": _CURATOR_SCHEMA,
    "strategist": _STRATEGIST_SCHEMA,
}


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _as_of_str(as_of: Any) -> str:
    if as_of is None:
        raise ValueError("as_of is required")
    if isinstance(as_of, datetime):
        return as_of.isoformat()
    if isinstance(as_of, date):
        return as_of.isoformat()
    if isinstance(as_of, str):
        if not as_of.strip():
            raise ValueError("as_of must be non-empty")
        return as_of
    return str(as_of)


def _render(
    *,
    role: Role,
    rubric: str,
    payload: dict[str, Any],
) -> RenderedPrompt:
    schema = json.loads(json.dumps(_SCHEMA_BY_ROLE[role]))
    schema_text = json.dumps(schema, sort_keys=True)
    prefix = (
        f"You are the {role} role (template {role}@{TEMPLATE_VERSION}, "
        f"schema {role}@{SCHEMA_VERSION}). {rubric} "
        f"Reply with strict JSON only matching this schema: {schema_text} "
        "Do not include markdown fences or extra keys."
    )
    volatile = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    messages = (
        {"role": "system", "content": prefix},
        {"role": "user", "content": volatile},
    )
    prefix_hash = _sha256_hex(prefix)
    canonical_messages = json.dumps(
        messages, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    prompt_hash = _sha256_hex(
        f"{role}@{TEMPLATE_VERSION}|{role}@{SCHEMA_VERSION}|{canonical_messages}"
    )
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": role, "schema": schema, "strict": True},
    }
    return RenderedPrompt(
        role=role,
        template_id=role,
        template_version=TEMPLATE_VERSION,
        schema_id=role,
        schema_version=SCHEMA_VERSION,
        messages=messages,
        json_schema=schema,
        response_format=response_format,
        cache_control=(0,),
        prefix_hash=prefix_hash,
        prompt_hash=prompt_hash,
    )


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def build_digestor_prompt(events: Any, *, as_of: Any) -> RenderedPrompt:
    """Build the ``digestor@1.0.0`` prompt for a batch of intel events."""
    payload = {"as_of": _as_of_str(as_of), "events": events}
    rubric = (
        "Digest each input event into exactly one brief citing its event_id. "
        "Score relevance from 0 (irrelevant) to 1 (highly relevant). "
        "List the entity ids the event names. Never invent event_ids."
    )
    return _render(role="digestor", rubric=rubric, payload=payload)


def build_sentiment_prompt(contexts: Any, *, as_of: Any) -> RenderedPrompt:
    """Build the ``sentiment@1.0.0`` prompt for per-symbol news contexts."""
    payload = {"as_of": _as_of_str(as_of), "contexts": contexts}
    rubric = (
        "Score each symbol's sentiment from 0 (most bearish) to 10 (most "
        "bullish). Label bearish below 4, neutral 4 to 6 inclusive, bullish "
        "above 6. Give a one-sentence rationale grounded in the context."
    )
    return _render(role="sentiment", rubric=rubric, payload=payload)


def build_curator_prompt(
    quant: Any,
    macro: Any,
    intel_digests: Any,
    *,
    target_size: Any,
    max_per_sector: Any,
    as_of: Any,
) -> RenderedPrompt:
    """Build the ``curator@1.0.0`` prompt for universe selection."""
    if isinstance(target_size, bool) or not isinstance(target_size, int):
        raise ValueError("target_size must be an int")
    if target_size <= 0:
        raise ValueError("target_size must be > 0")
    if isinstance(max_per_sector, bool) or not isinstance(max_per_sector, int):
        raise ValueError("max_per_sector must be an int")
    if max_per_sector <= 0:
        raise ValueError("max_per_sector must be > 0")
    payload = {
        "as_of": _as_of_str(as_of),
        "quant": quant,
        "macro": macro,
        "intel_digests": intel_digests,
        "target_size": target_size,
        "max_per_sector": max_per_sector,
    }
    rubric = (
        "Select symbols for the active universe using the target_size and "
        "max_per_sector fields in the user payload: at most target_size "
        "symbols total, with at most max_per_sector per sector. Prefer "
        "liquid, diversified names supported by both quant and macro "
        "evidence. Give a one-sentence rationale per selection."
    )
    return _render(role="curator", rubric=rubric, payload=payload)


def build_strategist_prompt(
    symbol: Any, research: Any, *, mode: str = "consult", as_of: Any
) -> RenderedPrompt:
    """Build the ``strategist@1.0.0`` prompt for one symbol."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    if mode not in ("consult", "negotiate", "reentry"):
        raise ValueError("mode must be 'consult', 'negotiate', or 'reentry'")
    payload = {
        "as_of": _as_of_str(as_of),
        "symbol": symbol,
        "research": research,
        "mode": mode,
    }
    rubric = (
        "The user payload provides symbol and mode. For mode consult "
        "decide keep or discard for that symbol; for modes negotiate and "
        "reentry decide uphold or allow. When uncertain, prefer "
        "keep/uphold (the fail-safe). Give a one-sentence rationale "
        "grounded in the research."
    )
    return _render(role="strategist", rubric=rubric, payload=payload)


# ---------------------------------------------------------------------------
# Strict JSON-schema validation (pure stdlib)
# ---------------------------------------------------------------------------


def _decimal_of(value: Any) -> Decimal:
    """Convert an int/float/Decimal to ``Decimal`` without float overflow.

    ``Decimal(int)`` is exact for arbitrarily large ints; floats go via
    ``str()`` so ``1e999``-style magnitudes never hit ``float()`` overflow.
    """
    if isinstance(value, bool):
        raise SchemaValidationError("boolean is not numeric")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise SchemaValidationError("number must be finite")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SchemaValidationError("number must be finite")
        return Decimal(str(value))
    raise SchemaValidationError(f"not numeric: {type(value).__name__}")


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            return False
        if isinstance(value, Decimal):
            return value.is_finite()
        return math.isfinite(value) if isinstance(value, float) else True
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    raise SchemaValidationError(f"unsupported schema type {expected!r}")


def _validate(value: Any, schema: Any, path: str) -> None:
    if not isinstance(schema, dict):
        raise SchemaValidationError(f"invalid schema at {path}")
    if len(schema) == 0:
        return
    # Combinators (best-effort support beyond the required keywords).
    if "allOf" in schema:
        subs = schema["allOf"]
        if not isinstance(subs, list):
            raise SchemaValidationError(f"invalid allOf at {path}")
        for sub in subs:
            _validate(value, sub, path)
    if "anyOf" in schema:
        subs = schema["anyOf"]
        if not isinstance(subs, list) or not subs:
            raise SchemaValidationError(f"invalid anyOf at {path}")
        if not any(_is_valid(value, sub) for sub in subs):
            raise SchemaValidationError(f"value at {path} matches no anyOf schema")
    if "oneOf" in schema:
        subs = schema["oneOf"]
        if not isinstance(subs, list) or not subs:
            raise SchemaValidationError(f"invalid oneOf at {path}")
        matches = sum(1 for sub in subs if _is_valid(value, sub))
        if matches != 1:
            raise SchemaValidationError(
                f"value at {path} must match exactly one oneOf schema"
            )
    if "enum" in schema:
        enum = schema["enum"]
        if not isinstance(enum, list) or not enum:
            raise SchemaValidationError(f"invalid enum at {path}")
        matched = False
        for item in enum:
            # bool must never equal int 1/0 in enum matching.
            if isinstance(value, bool) != isinstance(item, bool):
                continue
            if value == item and type(value) is type(item) or (
                isinstance(value, (int, float, Decimal))
                and not isinstance(value, bool)
                and isinstance(item, (int, float, Decimal))
                and not isinstance(item, bool)
                and value == item
            ):
                matched = True
                break
        if not matched:
            raise SchemaValidationError(f"value at {path} not in enum {enum!r}")
    if "type" in schema:
        expected = schema["type"]
        if isinstance(expected, list):
            if not expected or not any(
                _type_matches(value, str(exp)) for exp in expected
            ):
                raise SchemaValidationError(
                    f"value at {path} must be one of types {expected!r}"
                )
        elif isinstance(expected, str):
            if not _type_matches(value, expected):
                raise SchemaValidationError(
                    f"value at {path} must be type {expected!r}"
                )
        else:
            raise SchemaValidationError(f"invalid type at {path}")

    if isinstance(value, dict):
        if "required" in schema:
            required = schema["required"]
            if not isinstance(required, list):
                raise SchemaValidationError(f"invalid required at {path}")
            for key in required:
                if key not in value:
                    raise SchemaValidationError(
                        f"missing required key {key!r} at {path}"
                    )
        properties = schema.get("properties", {})
        if properties is not None and not isinstance(properties, dict):
            raise SchemaValidationError(f"invalid properties at {path}")
        properties = properties or {}
        for key, sub in properties.items():
            if key in value:
                _validate(value[key], sub, f"{path}.{key}")
        if "propertyNames" in schema:
            for key in value:
                _validate(key, schema["propertyNames"], f"{path}.propertyNames")
        additional = schema.get("additionalProperties", True)
        if additional is False:
            for key in value:
                if key not in properties:
                    raise SchemaValidationError(
                        f"additional property {key!r} not allowed at {path}"
                    )
        elif isinstance(additional, dict):
            for key in value:
                if key not in properties:
                    _validate(value[key], additional, f"{path}.{key}")
        if "minProperties" in schema:
            if len(value) < int(schema["minProperties"]):
                raise SchemaValidationError(f"object at {path} has too few properties")
        if "maxProperties" in schema:
            if len(value) > int(schema["maxProperties"]):
                raise SchemaValidationError(f"object at {path} has too many properties")

    if isinstance(value, list):
        if "items" in schema:
            items = schema["items"]
            if isinstance(items, dict):
                for i, item in enumerate(value):
                    _validate(item, items, f"{path}[{i}]")
            elif isinstance(items, list):
                for i, sub in enumerate(items):
                    if i < len(value):
                        _validate(value[i], sub, f"{path}[{i}]")
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            raise SchemaValidationError(f"array at {path} has too few items")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise SchemaValidationError(f"array at {path} has too many items")
        if schema.get("uniqueItems") is True:
            seen: list[Any] = []
            for item in value:
                if item in seen:
                    raise SchemaValidationError(f"array at {path} has duplicate items")
                seen.append(item)

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise SchemaValidationError(f"string at {path} shorter than minLength")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise SchemaValidationError(f"string at {path} longer than maxLength")
        if "pattern" in schema:
            try:
                if not re.search(str(schema["pattern"]), value):
                    raise SchemaValidationError(
                        f"string at {path} does not match pattern"
                    )
            except re.error as exc:
                raise SchemaValidationError(f"invalid pattern at {path}") from exc

    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise SchemaValidationError(f"number at {path} must be finite")
        if isinstance(value, Decimal) and not value.is_finite():
            raise SchemaValidationError(f"number at {path} must be finite")
        num = _decimal_of(value)

        def _bound(key: str) -> Decimal:
            bound_val = schema[key]
            if isinstance(bound_val, bool) or not isinstance(
                bound_val, (int, float, Decimal)
            ):
                raise SchemaValidationError(f"invalid {key} at {path}")
            if isinstance(bound_val, float) and not math.isfinite(bound_val):
                raise SchemaValidationError(f"invalid {key} at {path}")
            if isinstance(bound_val, Decimal) and not bound_val.is_finite():
                raise SchemaValidationError(f"invalid {key} at {path}")
            return _decimal_of(bound_val)

        if "minimum" in schema and num < _bound("minimum"):
            raise SchemaValidationError(f"number at {path} below minimum")
        if "maximum" in schema and num > _bound("maximum"):
            raise SchemaValidationError(f"number at {path} above maximum")
        if "exclusiveMinimum" in schema:
            bound = schema["exclusiveMinimum"]
            if isinstance(bound, bool):
                if bound and "minimum" in schema and num <= _bound("minimum"):
                    raise SchemaValidationError(
                        f"number at {path} must exceed minimum"
                    )
            elif num <= _bound("exclusiveMinimum"):
                raise SchemaValidationError(f"number at {path} below exclusiveMinimum")
        if "exclusiveMaximum" in schema:
            bound = schema["exclusiveMaximum"]
            if isinstance(bound, bool):
                if bound and "maximum" in schema and num >= _bound("maximum"):
                    raise SchemaValidationError(
                        f"number at {path} must be below maximum"
                    )
            elif num >= _bound("exclusiveMaximum"):
                raise SchemaValidationError(f"number at {path} above exclusiveMaximum")


def _is_valid(value: Any, schema: Any) -> bool:
    try:
        _validate(value, schema, "$")
        return True
    except (SchemaValidationError, ValueError, TypeError, OverflowError, RecursionError):
        return False


def _reject_duplicate_keys(pairs: list) -> dict:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise SchemaValidationError(f"duplicate key {key!r} in output")
        obj[key] = val
    return obj


def _reject_constant(token: str) -> Any:
    raise SchemaValidationError(f"non-standard JSON constant: {token}")


def _decimals_to_floats(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _decimals_to_floats(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decimals_to_floats(v) for v in value]
    return value


def validate_json_output(raw_text: str, schema: dict) -> dict:
    """Parse ``raw_text`` as strict JSON and validate it against ``schema``.

    Strict parse first: no markdown-fence stripping.  Any parse/shape
    violation raises :class:`SchemaValidationError`.
    """
    if not isinstance(raw_text, str):
        raise SchemaValidationError("raw output must be a string")
    if not isinstance(schema, dict):
        raise SchemaValidationError("schema must be a dict")
    try:
        parsed = json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_float=Decimal,
            parse_constant=_reject_constant,
        )
    except SchemaValidationError:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise SchemaValidationError(f"output is not valid JSON: {type(exc).__name__}") from None
    if not isinstance(parsed, dict):
        raise SchemaValidationError("output must be a JSON object")
    try:
        _validate(parsed, schema, "$")
    except SchemaValidationError:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise SchemaValidationError(
            f"output failed validation: {type(exc).__name__}"
        ) from None
    return _decimals_to_floats(parsed)


def build_repair_messages(
    rendered: RenderedPrompt, invalid_output: str, error: Any
) -> tuple[dict, ...]:
    """Build a single repair turn on the same model.

    Returns the original stable prefix + volatile payload, the invalid
    assistant output, and one user repair instruction quoting the
    validation error so the retry can correct itself.
    """
    schema_text = json.dumps(rendered.json_schema, sort_keys=True)
    repair = (
        f"Your previous output failed schema validation: {error}. "
        f"Previous output: {invalid_output} "
        f"Reply with strict JSON only matching this schema: {schema_text} "
        "Do not include markdown fences or extra keys."
    )
    return (
        *rendered.messages,
        {"role": "assistant", "content": invalid_output},
        {"role": "user", "content": repair},
    )


# ---------------------------------------------------------------------------
# Cache math (exact Decimal)
# ---------------------------------------------------------------------------


def cache_hit_rate(usage: Usage) -> Decimal:
    """Fraction of prompt tokens served from cache, as ``Decimal``."""
    if usage.prompt_tokens == 0:
        return Decimal("0")
    return Decimal(usage.cached_tokens) / Decimal(usage.prompt_tokens)


def cache_savings_usd(usage: Usage, model: ModelSpec) -> Decimal:
    """USD saved by cache reads versus paying full input price."""
    if usage.prompt_tokens == 0:
        return Decimal("0")
    return (
        Decimal(usage.cached_tokens)
        * (model.price_in_per_m - model.price_cache_read_per_m)
        / Decimal("1000000")
    )


__all__ = [
    "TEMPLATE_VERSION",
    "SCHEMA_VERSION",
    "build_digestor_prompt",
    "build_sentiment_prompt",
    "build_curator_prompt",
    "build_strategist_prompt",
    "validate_json_output",
    "build_repair_messages",
    "cache_hit_rate",
    "cache_savings_usd",
]
