"""Daily pre-market LLM sentiment generator (strictly budgeted & ban-enforced).

Rebuilt from 555 LOC -> ~175 LOC fixing all audit bugs:
  1. Removes legacy raw-HTTP OpenRouter bypass -> ALL calls go through LLMService
     with BudgetLedger + BANNED_MODELS (D-033) enforcement.
  2. Rejects boolean score coercion ({'score': true} is rejected, never 1.0).
  3. Canonicalizes symbols consistently via src.primitives.canonical_symbol.
  4. Reuses shared load_live_headlines() instead of broken news.jsonl fallback.
  5. Writes daily_sentiment.json atomically via atomic_write_json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from src.dashboard_v16_data import load_live_headlines
from src.llm.ledger import BudgetLedger
from src.llm.models import RenderedPrompt
from src.llm.router import Router
from src.llm.service import LLMService
from src.primitives import atomic_write_json, canonical_symbol, finite_or_none

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from LLM text, raising ValueError on malformed output."""
    text = str(raw_text or "").strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        match = _JSON_BLOCK_RE.search(text)
        if not match:
            raise ValueError("No JSON object found in LLM output")
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def _parse_score(value: Any) -> float | None:
    """Strictly parse a sentiment score in [1, 10]; rejects bool/NaN/Inf/out-of-range."""
    if isinstance(value, bool):
        return None
    num = finite_or_none(value)
    if num is None or not (1.0 <= num <= 10.0):
        return None
    return round(num, 2)


def validate_sentiment_payload(raw: dict[str, Any], allowed_symbols: set[str]) -> dict[str, dict[str, Any]]:
    """Validate and canonicalize sentiment payload (strictly rejecting bools and NaN)."""
    items = raw.get("sentiments") if isinstance(raw.get("sentiments"), list) else None
    out: dict[str, dict[str, Any]] = {}
    if items is not None:
        for item in items:
            if not isinstance(item, dict):
                continue
            sym = canonical_symbol(item.get("symbol"))
            score = _parse_score(item.get("score"))
            if sym and (not allowed_symbols or sym in allowed_symbols) and score is not None:
                out[sym] = {"score": score, "reason": str(item.get("reason") or "")[:240]}
    else:
        for key, val in raw.items():
            sym = canonical_symbol(key)
            if not isinstance(val, dict):
                continue
            score = _parse_score(val.get("score"))
            if sym and (not allowed_symbols or sym in allowed_symbols) and score is not None:
                out[sym] = {"score": score, "reason": str(val.get("reason") or "")[:240]}
    return out


def generate_daily_sentiment(
    *,
    symbols: list[str] | None = None,
    headlines_path: Path = Path("models/live_headlines.jsonl"),
    output_path: Path = Path(getattr(config, "DAILY_SENTIMENT_PATH", "daily_sentiment.json")),
    ledger_path: Path = Path("models/llm_budget_ledger.db"),
    dry_run: bool = False,
) -> dict[str, dict[str, Any]]:
    """Score live headlines per symbol through the budgeted LLMService."""
    if symbols is None:
        try:
            from ops.intel_collector import resolve_collector_universe

            raw_syms = resolve_collector_universe()
        except Exception:
            raw_syms = list(config.CORE_UNIVERSE)
    else:
        raw_syms = list(symbols)
    target_syms = [canonical_symbol(s) for s in raw_syms if canonical_symbol(s)]
    target_set = set(target_syms)
    headlines = load_live_headlines(headlines_path, limit=120)
    if not headlines:
        print("[sentiment] No live headlines available; skipping update.")
        return {}

    schema = {
        "type": "object",
        "properties": {
            "sentiments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "score": {"type": "number", "minimum": 1, "maximum": 10},
                        "reason": {"type": "string"},
                    },
                    "required": ["symbol", "score", "reason"],
                },
            }
        },
        "required": ["sentiments"],
    }
    prompt_body = json.dumps(
        {"symbols": target_syms, "headlines": [h.get("title", "") for h in headlines[:60]]},
        sort_keys=True,
    )
    rendered = RenderedPrompt(
        role="sentiment",
        template_id="daily_sentiment_v2",
        template_version="2",
        schema_id="daily_sentiment",
        schema_version="2",
        messages=(
            {"role": "system", "content": "Return JSON {sentiments: [{symbol, score (1..10), reason}]} only."},
            {"role": "user", "content": prompt_body},
        ),
        json_schema=schema,
        response_format={"type": "json_schema", "json_schema": {"name": "daily_sentiment", "schema": schema}},
        cache_control=(),
        prefix_hash=hashlib.sha256(b"daily_sentiment_v2").hexdigest(),
        prompt_hash=hashlib.sha256(prompt_body.encode()).hexdigest(),
    )
    if dry_run:
        return {}

    from src.llm.client import OpenRouterClient

    svc = LLMService(router=Router(), ledger=BudgetLedger(ledger_path), openrouter_client=OpenRouterClient())
    res = svc.call("sentiment", rendered, deterministic_fallback=lambda: {"sentiments": []})
    if not res.ok or not isinstance(res.data, dict):
        print(f"[sentiment] LLMService returned non-ok ({res.source}); preserving existing sentiment file.")
        return {}
    validated = validate_sentiment_payload(res.data, target_set)
    if validated:
        atomic_write_json(
            output_path,
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "scores": validated,
                **validated,
            },
            indent=2,
        )
    return validated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate daily pre-market sentiment via budgeted LLMService")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    generate_daily_sentiment(dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
