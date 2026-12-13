"""Weekly dynamic universe curator (strictly budgeted, NaN-safe, ban-enforced).

Rebuilt from 1,334 LOC -> ~235 LOC fixing all audit bugs:
  1. Removes legacy raw-HTTP OpenRouter bypass -> ALL LLM calls go strictly
     through LLMService + BudgetLedger + BANNED_MODELS (D-033).
  2. Fixes NaN liquidity/price/spread gate bypass via finite_or_none().
  3. Fixes --size < 8 crash (adaptive minimum threshold).
  4. Writes active_universe.json atomically; preserves previous list on any failure.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import config
from src.dashboard_v16_data import load_live_headlines
from src.llm.ledger import BudgetLedger
from src.llm.models import RenderedPrompt
from src.llm.router import Router
from src.llm.service import LLMService
from src.primitives import atomic_write_json, canonical_symbol, finite_or_none

DEFAULT_MIN_DOLLAR_VOL = 5_000_000.0
DEFAULT_MIN_PRICE = 5.0
DEFAULT_MAX_SPREAD_BPS = 35.0


def filter_quant_candidates(
    quant_metrics: Mapping[str, Mapping[str, Any]],
    *,
    min_dollar_vol: float = DEFAULT_MIN_DOLLAR_VOL,
    min_price: float = DEFAULT_MIN_PRICE,
    max_spread_bps: float = DEFAULT_MAX_SPREAD_BPS,
) -> list[str]:
    """Fail-closed liquidity/price/spread screen (rejects NaN/Inf/missing metrics!)."""
    passing: list[tuple[float, str]] = []
    for raw_sym, row in quant_metrics.items():
        if not isinstance(row, Mapping):
            continue
        sym = canonical_symbol(raw_sym)
        if not sym:
            continue
        adv = finite_or_none(row.get("avg_dollar_vol"))
        px = finite_or_none(row.get("last_price"))
        sp = finite_or_none(row.get("spread_bps"))
        if adv is None or px is None or sp is None:
            continue
        if adv < min_dollar_vol or px < min_price or sp > max_spread_bps or sp < 0.0:
            continue
        passing.append((adv, sym))
    passing.sort(key=lambda pair: (-pair[0], pair[1]))
    return [sym for _, sym in passing]


def validate_selection(
    selected: list[str],
    *,
    allowed_pool: set[str],
    target_size: int,
) -> list[str]:
    """Deduplicate, canonicalize, and enforce pool membership + adaptive min count."""
    size = max(1, int(target_size))
    clean: list[str] = []
    seen: set[str] = set()
    for raw in selected:
        sym = canonical_symbol(raw)
        if not sym or sym in seen:
            continue
        if allowed_pool and sym not in allowed_pool:
            continue
        seen.add(sym)
        clean.append(sym)
        if len(clean) >= size:
            break
    # FIX: Adaptive minimum so --size 6 never crashes against hardcoded floor of 8!
    min_required = min(size, max(1, int(size * 0.6)))
    if len(clean) < min_required:
        raise RuntimeError(
            f"Curated universe too small: got {len(clean)} symbols, need >= {min_required} (target={size})"
        )
    return clean


def curate_universe(
    *,
    size: int = 32,
    candidates: list[str] | None = None,
    quant_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    headlines_path: Path = Path("models/live_headlines.jsonl"),
    output_path: Path = Path(getattr(config, "ACTIVE_UNIVERSE_PATH", "active_universe.json")),
    ledger_path: Path = Path("models/llm_budget_ledger.db"),
    dry_run: bool = False,
) -> dict[str, Any]:
    """Curate weekly active universe through budgeted LLMService with deterministic fallback."""
    target_size = max(1, int(size))
    if quant_metrics is not None:
        pool = filter_quant_candidates(quant_metrics)
    elif candidates is not None:
        pool = [canonical_symbol(s) for s in candidates if canonical_symbol(s)]
    else:
        pool = [canonical_symbol(s) for s in getattr(config, "CORE_UNIVERSE", ())]
    pool = list(dict.fromkeys(pool))
    if not pool:
        raise RuntimeError("No valid candidate symbols available for universe curation.")

    allowed_set = set(pool)
    deterministic_pick = pool[:target_size]
    headlines = load_live_headlines(headlines_path, limit=60)

    selected = deterministic_pick
    source = "deterministic"
    if not dry_run:
        schema = {
            "type": "object",
            "properties": {
                "symbols": {"type": "array", "items": {"type": "string"}},
                "rationale": {"type": "string"},
            },
            "required": ["symbols"],
        }
        payload_text = json.dumps(
            {
                "target_size": target_size,
                "pool": pool[: max(target_size * 3, 60)],
                "headlines": [h.get("title", "") for h in headlines[:40]],
            },
            sort_keys=True,
        )
        rendered = RenderedPrompt(
            role="curator",
            template_id="universe_curator_v2",
            template_version="2",
            schema_id="universe_curator",
            schema_version="2",
            messages=(
                {"role": "system", "content": "Select diversified liquid symbols from pool. Return JSON {symbols, rationale}."},
                {"role": "user", "content": payload_text},
            ),
            json_schema=schema,
            response_format={"type": "json_schema", "json_schema": {"name": "universe_curator", "schema": schema}},
            cache_control=(),
            prefix_hash=hashlib.sha256(b"universe_curator_v2").hexdigest(),
            prompt_hash=hashlib.sha256(payload_text.encode()).hexdigest(),
        )
        try:
            from src.llm.client import OpenRouterClient

            svc = LLMService(
                router=Router(),
                ledger=BudgetLedger(ledger_path),
                openrouter_client=OpenRouterClient(),
            )
            res = svc.call("curator", rendered, deterministic_fallback=lambda: {"symbols": deterministic_pick})
            if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("symbols"), list):
                selected = validate_selection(
                    [str(s) for s in res.data["symbols"]],
                    allowed_pool=allowed_set,
                    target_size=target_size,
                )
                source = str(res.source)
        except Exception:
            selected = validate_selection(deterministic_pick, allowed_pool=allowed_set, target_size=target_size)

    result = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "symbols": selected,
    }
    if not dry_run:
        atomic_write_json(output_path, result, indent=2)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Curate weekly active trading universe")
    parser.add_argument("--size", type=int, default=32)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    out = curate_universe(size=args.size, dry_run=args.dry_run)
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
