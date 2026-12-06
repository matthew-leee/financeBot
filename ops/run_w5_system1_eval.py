"""Manual-only capped System 1 capture for RD-04 / RD-06 (SPEC-W5-04).

NEVER run by pytest.  The only live-network path in the repository for Wave 5;
this script must be invoked by a human (or the orchestrator) once, deliberately,
with a hard ``$0.08`` cap.  The ledger lives inside ``tempfile.TemporaryDirectory``
so zero ``*.db`` files can ever land in the repository.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.system1.client import (
    SYSTEMONE_DEFAULT_MODEL,
    SYSTEMONE_ENDPOINT,
    SystemOneClient,
    SystemOneError,
    compute_idempotency_key,
    resolve_openrouter_api_key,
    validate_system1_model,
)
from src.system1.eval_rd04_rd06 import (
    EVAL_SCHEMA_VERSION,
    MAX_W5_EVAL_BUDGET_USD as _SPEC_CAP,
    RD04_EXPECTED_RESOLVED_MODEL,
    RD04_PROVIDER,
    RUBRIC_IDS,
    assert_no_secrets_in_text,
    build_eval_scenarios,
    corpus_digest,
    evaluate_snapshot,
    render_rd04_markdown,
    render_rd06_markdown,
)
from src.system1.ledger import (
    SystemOneBudgetExceededError,
    SystemOneBudgetLedger,
)
from src.system1.rubrics import build_rubric_request

MAX_W5_EVAL_BUDGET_USD = Decimal("0.08")
assert MAX_W5_EVAL_BUDGET_USD == _SPEC_CAP

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RD01 = PROJECT_ROOT / "tests" / "intel" / "fixtures" / "rd01_sample_corpus.json"
DEFAULT_RD08 = PROJECT_ROOT / "tests" / "intel" / "fixtures" / "rd08_adversarial_corpus.json"
DEFAULT_SNAPSHOT = PROJECT_ROOT / "tests" / "system1" / "fixtures" / "w5_system1_snapshot.json"
DEFAULT_RD04 = PROJECT_ROOT / "artifacts" / "research" / "RD-04-system1-edge.md"
DEFAULT_RD06 = PROJECT_ROOT / "artifacts" / "research" / "RD-06-system1-models.md"

_STATE_KEY_BY_RUBRIC = {
    "catalyst_authenticity": "catalyst_state",
    "macro_regime_alignment": "macro_state",
    "thesis_integrity": "thesis_state",
}


def _error_call(
    *,
    scenario_id: str,
    rubric_id: str,
    error: Exception,
    model_requested: str,
    request_key: str | None = None,
) -> dict[str, Any]:
    return {
        "scenario_id": scenario_id,
        "rubric_id": rubric_id,
        "schema_valid": False,
        "error": type(error).__name__,
        "request_key": request_key,
        "model_requested": model_requested,
        "model_resolved": None,
        "provider": None,
        "choice": None,
        "choice_probabilities": {},
        "confidence": None,
        "latency_ms": 0,
        "usage": None,
        "cost_usd": "0",
    }


def run_w5_system1_eval(
    *,
    snapshot_out: Path | None = None,
    rd04_out: Path | None = None,
    rd06_out: Path | None = None,
    max_budget_usd: Decimal = MAX_W5_EVAL_BUDGET_USD,
    transport: Any = None,
    api_key: str | None = None,
    rd01_path: Path | None = None,
    rd08_path: Path | None = None,
    model_id: str = SYSTEMONE_DEFAULT_MODEL,
) -> dict[str, Any]:
    if isinstance(max_budget_usd, Decimal):
        cap = max_budget_usd
    else:
        try:
            cap = Decimal(str(max_budget_usd))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"max_budget_usd must be a Decimal-compatible number: {exc}") from exc
    if cap <= 0 or cap > MAX_W5_EVAL_BUDGET_USD:
        raise ValueError(f"max_budget_usd must be in (0, {MAX_W5_EVAL_BUDGET_USD}], got {cap}")
    validate_system1_model(model_id)
    if api_key is None:
        # Resolve before touching a ledger/network so a missing key fails closed.
        api_key = resolve_openrouter_api_key()

    snapshot_out = Path(snapshot_out) if snapshot_out is not None else DEFAULT_SNAPSHOT
    rd04_out = Path(rd04_out) if rd04_out is not None else DEFAULT_RD04
    rd06_out = Path(rd06_out) if rd06_out is not None else DEFAULT_RD06
    scenarios = build_eval_scenarios(
        Path(rd01_path) if rd01_path is not None else DEFAULT_RD01,
        Path(rd08_path) if rd08_path is not None else DEFAULT_RD08,
    )
    digest = corpus_digest(scenarios)
    captured_at = datetime.now(timezone.utc).isoformat()
    calls: list[dict[str, Any]] = []
    budget_exhausted = False
    with tempfile.TemporaryDirectory() as tmp:
        ledger = SystemOneBudgetLedger(
            Path(tmp) / "w5_eval_ledger.db", daily_limit_usd=cap
        )
        client = SystemOneClient(
            endpoint=SYSTEMONE_ENDPOINT,
            api_key=api_key,
            ledger=ledger,
            transport=transport,
        )
        for scenario in scenarios:
            scenario_id = str(scenario["scenario_id"])
            for rubric_id in RUBRIC_IDS:
                state = scenario[_STATE_KEY_BY_RUBRIC[rubric_id]]
                request_key: str | None = None
                try:
                    request = build_rubric_request(rubric_id, state, model_id=model_id)
                    request_key = compute_idempotency_key(request)
                    response = client.decide(request)
                except SystemOneBudgetExceededError as exc:
                    budget_exhausted = True
                    calls.append(
                        _error_call(
                            scenario_id=scenario_id,
                            rubric_id=rubric_id,
                            error=exc,
                            model_requested=model_id,
                            request_key=request_key,
                        )
                    )
                    break
                except SystemOneError as exc:
                    calls.append(
                        _error_call(
                            scenario_id=scenario_id,
                            rubric_id=rubric_id,
                            error=exc,
                            model_requested=model_id,
                            request_key=request_key,
                        )
                    )
                    continue
                except Exception as exc:
                    calls.append(
                        _error_call(
                            scenario_id=scenario_id,
                            rubric_id=rubric_id,
                            error=exc,
                            model_requested=model_id,
                            request_key=request_key,
                        )
                    )
                    continue
                cost = ledger.compute_actual_cost_usd(response.usage)
                calls.append(
                    {
                        "scenario_id": scenario_id,
                        "rubric_id": rubric_id,
                        "schema_valid": True,
                        "error": None,
                        "request_key": request_key,
                        "model_requested": response.requested_model_id,
                        "model_resolved": response.model_id,
                        "provider": response.provider,
                        "choice": response.choice,
                        "choice_probabilities": dict(response.choice_probabilities),
                        "confidence": response.confidence,
                        "latency_ms": int(response.latency_ms),
                        "usage": {
                            "input_tokens": int(response.usage.input_tokens),
                            "output_tokens": int(response.usage.output_tokens),
                            "provider_cost_usd": (
                                format(response.usage.provider_cost_usd, "f")
                                if response.usage.provider_cost_usd is not None
                                else None
                            ),
                        },
                        "cost_usd": format(cost, "f"),
                    }
                )
            if budget_exhausted:
                break
        totals = ledger.day_totals()
        total_cost = totals.spent_usd
    if total_cost > cap:
        raise RuntimeError(f"System 1 capture overran the hard cap: {total_cost} > {cap}")
    errors = [call for call in calls if not call["schema_valid"]]
    snapshot: dict[str, Any] = {
        "schema_version": EVAL_SCHEMA_VERSION,
        "captured_at": captured_at,
        "is_live_api_synthetic_corpus_capture": True,
        "live_out_of_sample_n": 0,
        "budget_cap_usd": format(cap, "f"),
        "total_cost_usd": format(total_cost, "f"),
        "within_budget_cap": total_cost <= cap,
        "budget_exhausted": budget_exhausted,
        "corpus_digest": digest,
        "model": {
            "requested_model_id": model_id,
            "expected_resolved_model_id": RD04_EXPECTED_RESOLVED_MODEL,
            "provider": RD04_PROVIDER,
            "endpoint": SYSTEMONE_ENDPOINT,
        },
        "capture_error_count": len(errors),
        "scenarios": scenarios,
        "calls": calls,
    }
    evaluation = evaluate_snapshot(snapshot)
    rd04_text = render_rd04_markdown(snapshot, evaluation["rd04"])
    rd06_text = render_rd06_markdown(snapshot, evaluation["rd06"])
    snapshot_text = json.dumps(snapshot, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    assert_no_secrets_in_text(snapshot_text)
    assert_no_secrets_in_text(rd04_text)
    assert_no_secrets_in_text(rd06_text)
    snapshot_out.parent.mkdir(parents=True, exist_ok=True)
    rd04_out.parent.mkdir(parents=True, exist_ok=True)
    rd06_out.parent.mkdir(parents=True, exist_ok=True)
    snapshot_out.write_text(snapshot_text, encoding="utf-8")
    rd04_out.write_text(rd04_text, encoding="utf-8")
    rd06_out.write_text(rd06_text, encoding="utf-8")
    return snapshot


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the capped W5 System 1 capture (manual only; never pytest)."
    )
    parser.add_argument("--snapshot-out", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--rd04-out", type=Path, default=DEFAULT_RD04)
    parser.add_argument("--rd06-out", type=Path, default=DEFAULT_RD06)
    parser.add_argument("--max-budget-usd", type=str, default=str(MAX_W5_EVAL_BUDGET_USD))
    parser.add_argument("--rd01", type=Path, default=DEFAULT_RD01)
    parser.add_argument("--rd08", type=Path, default=DEFAULT_RD08)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cap = Decimal(str(args.max_budget_usd))
    except (InvalidOperation, ValueError, TypeError):
        print("invalid --max-budget-usd", file=sys.stderr)
        return 2
    if cap <= 0 or cap > MAX_W5_EVAL_BUDGET_USD:
        print(f"--max-budget-usd must be in (0, {MAX_W5_EVAL_BUDGET_USD}]", file=sys.stderr)
        return 2
    try:
        snapshot = run_w5_system1_eval(
            snapshot_out=args.snapshot_out,
            rd04_out=args.rd04_out,
            rd06_out=args.rd06_out,
            max_budget_usd=cap,
            rd01_path=args.rd01,
            rd08_path=args.rd08,
        )
    except (SystemOneError, RuntimeError, ValueError) as exc:
        # Client/ledger messages are already secret-scrubbed; never echo a key.
        print(f"capture failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    evaluation = evaluate_snapshot(snapshot)
    print(
        f"captured {len(snapshot['calls'])} calls; "
        f"total_cost_usd={snapshot['total_cost_usd']} "
        f"within_budget={snapshot['within_budget_cap']} "
        f"rd04={evaluation['rd04']['verdict']} rd06={evaluation['rd06']['verdict']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "MAX_W5_EVAL_BUDGET_USD",
    "DEFAULT_SNAPSHOT",
    "DEFAULT_RD04",
    "DEFAULT_RD06",
    "run_w5_system1_eval",
    "build_parser",
    "main",
]
