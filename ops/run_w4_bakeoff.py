"""Manual-only capped bake-off capture (SPEC-W4-03).

NEVER run by pytest. Enforces MAX_BAKEOFF_BUDGET_USD via a throwaway
BudgetLedger in a TemporaryDirectory (no *.db in the repo), reserving
before every call and reconciling (or releasing on error) afterwards.
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.llm.agy_client import AgyClient
from src.llm.bakeoff import (
    BAKEOFF_SCHEMA_VERSION,
    MAX_BAKEOFF_BUDGET_USD as _BAKEOFF_CAP,
    TIER_A_CANDIDATES,
    TIER_B_PRIMARY_MODEL,
    build_curator_scenarios,
    build_sentiment_scenarios,
    build_strategist_scenarios,
    corpus_digest,
    evaluate_snapshot,
    load_wave3_bakeoff_corpus,
    render_rd05_markdown,
    render_rd07_markdown,
)
from src.llm.client import OpenRouterClient
from src.llm.ledger import BudgetLedger, estimate_max_cost_usd
from src.llm.models import ChatRequest
from src.llm.prompts import (
    SCHEMA_VERSION,
    TEMPLATE_VERSION,
    build_curator_prompt,
    build_digestor_prompt,
    build_sentiment_prompt,
    build_strategist_prompt,
)
from src.llm.router import Router, default_catalog

MAX_BAKEOFF_BUDGET_USD = Decimal("0.35")
assert MAX_BAKEOFF_BUDGET_USD == _BAKEOFF_CAP

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RD01 = PROJECT_ROOT / "tests" / "intel" / "fixtures" / "rd01_sample_corpus.json"
DEFAULT_RD08 = PROJECT_ROOT / "tests" / "intel" / "fixtures" / "rd08_adversarial_corpus.json"
DEFAULT_SNAPSHOT = PROJECT_ROOT / "tests" / "llm" / "fixtures" / "w4_bakeoff_snapshot.json"
DEFAULT_RD07 = PROJECT_ROOT / "artifacts" / "research" / "RD-07-model-bakeoff.md"
DEFAULT_RD05 = PROJECT_ROOT / "artifacts" / "research" / "RD-05-intel-llm.md"


def _accepts(callable_obj, name: str) -> bool:
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def run_bakeoff(
    *,
    snapshot_out: Path | None = None,
    rd07_out: Path | None = None,
    rd05_out: Path | None = None,
    max_budget_usd: Decimal = MAX_BAKEOFF_BUDGET_USD,
    batch_size: int = 10,
    openrouter_client: Any = None,
    agy_client: Any = None,
    rd01_path: Path | None = None,
    rd08_path: Path | None = None,
) -> dict[str, Any]:
    if isinstance(max_budget_usd, Decimal):
        cap = max_budget_usd
    else:
        cap = Decimal(str(max_budget_usd))
    if cap <= 0 or cap > MAX_BAKEOFF_BUDGET_USD:
        raise ValueError(f"max_budget_usd must be in (0, {MAX_BAKEOFF_BUDGET_USD}], got {cap}")
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
        raise ValueError(f"batch_size must be a positive int, got {batch_size!r}")
    snapshot_out = Path(snapshot_out) if snapshot_out is not None else DEFAULT_SNAPSHOT
    rd07_out = Path(rd07_out) if rd07_out is not None else DEFAULT_RD07
    rd05_out = Path(rd05_out) if rd05_out is not None else DEFAULT_RD05
    corpus = load_wave3_bakeoff_corpus(rd01_path or DEFAULT_RD01, rd08_path or DEFAULT_RD08)
    digest = corpus_digest(corpus)
    catalog = default_catalog()
    router = Router()
    or_client = openrouter_client or OpenRouterClient()
    agy = agy_client or AgyClient()
    captured_at = datetime.now(timezone.utc).isoformat()

    runs: list[dict[str, Any]] = []
    counter = 0

    def _next_id(role: str, model_id: str) -> str:
        nonlocal counter
        counter += 1
        return f"{role}-{model_id.replace('/', '-')}-{counter}"

    with tempfile.TemporaryDirectory() as tmp:
        ledger = BudgetLedger(Path(tmp) / "bakeoff.db", daily_limit_usd=cap)

        # Tier-A: digestor + sentiment for each candidate.
        digestor_batches = [corpus[i:i + batch_size] for i in range(0, len(corpus), batch_size)]
        sentiment_scenarios = build_sentiment_scenarios(corpus)

        for model_id in TIER_A_CANDIDATES:
            spec = catalog[model_id]
            # -- digestor --
            calls: list[dict[str, Any]] = []
            for batch in digestor_batches:
                events_payload = [
                    {
                        "event_id": e["event_id"],
                        "source": e["source"],
                        "entity_ids": list(e["entity_ids"]),
                        "title": e["title"],
                        "body": e["body"],
                        "available_at": e["available_at"],
                    }
                    for e in batch
                ]
                rendered = build_digestor_prompt(events_payload, as_of=captured_at)
                call_id = _next_id("digestor", model_id)
                max_cost = estimate_max_cost_usd(rendered.messages, 4096, spec) * Decimal("4")
                reservation = ledger.reserve(call_id=call_id, role="digestor",
                                             model_id=model_id, max_cost_usd=max_cost,
                                             provider=spec.provider)
                req = ChatRequest(model_id=model_id, messages=rendered.messages, max_tokens=4096,
                                  temperature=0.0, response_format=rendered.response_format,
                                  json_schema=rendered.json_schema, logprobs=False,
                                  cache_control=rendered.cache_control, idempotency_key=call_id,
                                  reasoning_effort="low", timeout_seconds=90.0)
                try:
                    if _accepts(or_client.chat, "allowed_model_aliases"):
                        response = or_client.chat(req, allowed_model_aliases=spec.canonical_aliases)
                    else:
                        response = or_client.chat(req)
                except BaseException as exc:
                    ledger.release(reservation, reason=f"{type(exc).__name__}")
                    raise
                ledger.reconcile(reservation, usage=response.usage, model=spec)
                calls.append({
                    "call_id": call_id, "raw_text": response.content,
                    "latency_ms": int(response.latency_ms),
                    "usage": {"prompt_tokens": response.usage.prompt_tokens,
                              "completion_tokens": response.usage.completion_tokens,
                              "cached_tokens": response.usage.cached_tokens,
                              "cache_write_tokens": response.usage.cache_write_tokens,
                              "reasoning_tokens": response.usage.reasoning_tokens,
                              "provider_cost_usd": (str(response.usage.provider_cost_usd)
                                                   if response.usage.provider_cost_usd is not None else None)},
                    "input_event_ids": [e["event_id"] for e in batch],
                    "input_symbols": [],
                    "gold_entities_by_event_id": {e["event_id"]: list(e["gold_entities"]) for e in batch},
                    "gold_horizons_by_event_id": {e["event_id"]: e["gold_causal_horizon"] for e in batch},
                })
            runs.append({"role": "digestor", "model_id": model_id, "calls": calls})

            # -- sentiment --
            calls = []
            for sc in sentiment_scenarios:
                rendered = build_sentiment_prompt(sc["contexts"], as_of=captured_at)
                call_id = _next_id("sentiment", model_id)
                max_cost = estimate_max_cost_usd(rendered.messages, 4096, spec) * Decimal("4")
                reservation = ledger.reserve(call_id=call_id, role="sentiment",
                                             model_id=model_id, max_cost_usd=max_cost,
                                             provider=spec.provider)
                req = ChatRequest(model_id=model_id, messages=rendered.messages, max_tokens=4096,
                                  temperature=0.0, response_format=rendered.response_format,
                                  json_schema=rendered.json_schema, logprobs=False,
                                  cache_control=rendered.cache_control, idempotency_key=call_id,
                                  reasoning_effort="low", timeout_seconds=90.0)
                try:
                    if _accepts(or_client.chat, "allowed_model_aliases"):
                        response = or_client.chat(req, allowed_model_aliases=spec.canonical_aliases)
                    else:
                        response = or_client.chat(req)
                except BaseException as exc:
                    ledger.release(reservation, reason=f"{type(exc).__name__}")
                    raise
                ledger.reconcile(reservation, usage=response.usage, model=spec)
                calls.append({
                    "call_id": call_id, "raw_text": response.content,
                    "latency_ms": int(response.latency_ms),
                    "usage": {"prompt_tokens": response.usage.prompt_tokens,
                              "completion_tokens": response.usage.completion_tokens,
                              "cached_tokens": response.usage.cached_tokens,
                              "cache_write_tokens": response.usage.cache_write_tokens,
                              "reasoning_tokens": response.usage.reasoning_tokens,
                              "provider_cost_usd": (str(response.usage.provider_cost_usd)
                                                   if response.usage.provider_cost_usd is not None else None)},
                    "input_event_ids": [], "input_symbols": list(sc["symbols"]),
                    "gold_symbols": list(sc["gold_symbols"]),
                })
            runs.append({"role": "sentiment", "model_id": model_id, "calls": calls})

        # Tier-B: curator + strategist via AGY ($0.00 OpenRouter spend).
        tier_b_spec = catalog[TIER_B_PRIMARY_MODEL]
        for role, scenarios in (("curator", build_curator_scenarios(corpus)),
                                ("strategist", build_strategist_scenarios(corpus))):
            cap_for_role = router.route_for(role).daily_call_cap  # type: ignore[arg-type]
            calls = []
            for sc in scenarios:
                if role == "curator":
                    rendered = build_curator_prompt(sc["quant"], sc["macro"], sc["intel_digests"],
                                                    target_size=sc["target_size"],
                                                    max_per_sector=sc["max_per_sector"], as_of=captured_at)
                    input_syms = list(sc["available_symbols"])
                    gold_symbols = list(sc["gold_symbols"])
                else:
                    rendered = build_strategist_prompt(sc["symbol"], sc["research"],
                                                       mode=sc["mode"], as_of=captured_at)
                    input_syms = [sc["symbol"]]
                    gold_symbols = list(sc["gold_symbols"])
                call_id = _next_id(role, TIER_B_PRIMARY_MODEL)
                max_cost = estimate_max_cost_usd(rendered.messages, 8192, tier_b_spec)
                reservation = ledger.reserve(call_id=call_id, role=role, model_id=TIER_B_PRIMARY_MODEL,
                                             max_cost_usd=max_cost, provider="antigravity",
                                             daily_call_cap=cap_for_role)
                req = ChatRequest(model_id=TIER_B_PRIMARY_MODEL, messages=rendered.messages,
                                  max_tokens=8192, temperature=0.0,
                                  response_format=rendered.response_format,
                                  json_schema=rendered.json_schema, logprobs=False,
                                  cache_control=rendered.cache_control, idempotency_key=call_id,
                                  reasoning_effort="high", timeout_seconds=180.0)
                try:
                    if _accepts(agy.chat, "cli_model_arg"):
                        response = agy.chat(req, cli_model_arg="gemini-4-carbon-high")
                    else:
                        response = agy.chat(req)
                except BaseException as exc:
                    ledger.release(reservation, reason=f"{type(exc).__name__}")
                    raise
                ledger.reconcile(reservation, usage=response.usage, model=tier_b_spec)
                calls.append({
                    "call_id": call_id, "raw_text": response.content,
                    "latency_ms": int(response.latency_ms),
                    "usage": {"prompt_tokens": response.usage.prompt_tokens,
                              "completion_tokens": response.usage.completion_tokens,
                              "cached_tokens": response.usage.cached_tokens,
                              "cache_write_tokens": response.usage.cache_write_tokens,
                              "reasoning_tokens": response.usage.reasoning_tokens,
                              "provider_cost_usd": (str(response.usage.provider_cost_usd)
                                                   if response.usage.provider_cost_usd is not None else None)},
                    "input_event_ids": [], "input_symbols": input_syms,
                    "gold_symbols": gold_symbols,
                })
            runs.append({"role": role, "model_id": TIER_B_PRIMARY_MODEL, "calls": calls})

    snapshot: dict[str, Any] = {
        "schema_version": BAKEOFF_SCHEMA_VERSION,
        "captured_at": captured_at,
        "budget_cap_usd": str(cap),
        "template_version": TEMPLATE_VERSION,
        "schema_version_prompts": SCHEMA_VERSION,
        "corpus_digest": digest,
        "runs": runs,
    }
    evaluation = evaluate_snapshot(snapshot)
    snapshot_out.parent.mkdir(parents=True, exist_ok=True)
    snapshot_out.write_text(json.dumps(snapshot, sort_keys=True, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    rd07_out.parent.mkdir(parents=True, exist_ok=True)
    rd07_out.write_text(render_rd07_markdown(evaluation), encoding="utf-8")
    rd05_out.parent.mkdir(parents=True, exist_ok=True)
    rd05_out.write_text(render_rd05_markdown(evaluation), encoding="utf-8")
    return snapshot


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the capped W4 bake-off capture (manual only).")
    parser.add_argument("--snapshot-out", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--rd07-out", type=Path, default=DEFAULT_RD07)
    parser.add_argument("--rd05-out", type=Path, default=DEFAULT_RD05)
    parser.add_argument("--max-budget-usd", type=str, default=str(MAX_BAKEOFF_BUDGET_USD))
    parser.add_argument("--batch-size", type=int, default=10)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cap = Decimal(str(args.max_budget_usd))
    except Exception:
        print("invalid --max-budget-usd", file=sys.stderr)
        return 2
    if cap <= 0 or cap > MAX_BAKEOFF_BUDGET_USD:
        print(f"--max-budget-usd must be in (0, {MAX_BAKEOFF_BUDGET_USD}]", file=sys.stderr)
        return 2
    snapshot = run_bakeoff(snapshot_out=args.snapshot_out, rd07_out=args.rd07_out,
                           rd05_out=args.rd05_out, max_budget_usd=cap, batch_size=args.batch_size)
    ev = evaluate_snapshot(snapshot)
    print(f"captured {sum(len(r['calls']) for r in snapshot['runs'])} calls; "
          f"total_openrouter_spend_usd={ev.total_openrouter_spend_usd} within_budget={ev.within_budget_cap}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["MAX_BAKEOFF_BUDGET_USD", "run_bakeoff", "build_parser", "main"]
