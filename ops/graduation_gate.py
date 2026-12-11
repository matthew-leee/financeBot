"""Independent per-engine graduation gate (SPEC-W7-06, FBOT-07).

Pure, deterministic evaluator plus a read-only CLI.  No ``--force`` or
``--override`` flag exists: both are accepted only to be refused with
exit code 2, matching ``ops/final_decision.py`` / ``ops/deploy_gate.py``.

Verdicts per engine:

* ``GRADUATE_LIVE``    - thresholds met; eligible for Wave 7B arming.
* ``KILL_AND_REBUILD`` - sufficient evidence of a negative thesis.
* ``CONTINUE_PAPER``   - insufficient evidence; keep papering.

Non-finite / bool / missing required numeric fields fail closed: the
engine is never ``GRADUATE_LIVE``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

# Running ``python ops/graduation_gate.py`` puts ``ops/`` on sys.path, not
# the repo root; add the root once so the documented CLI form works.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

__all__ = [
    "VALID_VERDICTS",
    "ENGINE_IDS",
    "EngineGraduationVerdict",
    "GraduationGateReport",
    "build_parser",
    "canonical_json",
    "evaluate_engine",
    "evaluate_graduation_gate",
    "load_inputs_document",
    "main",
    "render_markdown",
]

VALID_VERDICTS = frozenset({"GRADUATE_LIVE", "CONTINUE_PAPER", "KILL_AND_REBUILD"})
ENGINE_IDS: tuple[str, ...] = ("1A", "1B", "2A", "2B", "3")

#: Spec floor for engine 1A opportunities. Submitted metrics may only
#: raise this bar (``max(MIN_1A_OPPS, submitted)``), never lower it:
#: a caller-lowerable threshold would be an input-file override channel
#: and is forbidden (zero-override rule). No other engine reads any
#: threshold from submitted metrics; all other thresholds are hard-coded.
MIN_1A_OPPS = 20.0


def canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _finite(value: Any) -> float | None:
    """Return ``float(value)`` or ``None`` when non-finite / bool / missing."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class EngineGraduationVerdict:
    """One engine verdict; permanent history lives in the CLI input."""

    engine_id: str
    verdict: str
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasons", tuple(str(r) for r in self.reasons))
        if self.verdict not in VALID_VERDICTS:
            raise ValueError(f"invalid verdict: {self.verdict!r}")


@dataclass(frozen=True)
class GraduationGateReport:
    """Deterministic report; ``receipt_sha256`` hashes the stable payload."""

    engines: Mapping[str, EngineGraduationVerdict]
    receipt_sha256: str = ""
    generated_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "engines", MappingProxyType(dict(self.engines)))
        if not self.receipt_sha256:
            object.__setattr__(self, "receipt_sha256", self._compute_receipt())
        elif self.receipt_sha256 != self._compute_receipt():
            raise ValueError("receipt_sha256 does not match canonical payload")

    def _stable_payload(self) -> dict[str, Any]:
        return {
            "engines": {
                engine_id: {
                    "verdict": verdict.verdict,
                    "reasons": list(verdict.reasons),
                }
                for engine_id, verdict in dict(self.engines).items()
            }
        }

    def _compute_receipt(self) -> str:
        return _sha256(self._stable_payload())

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "engines": {
                engine_id: {
                    "verdict": verdict.verdict,
                    "reasons": list(verdict.reasons),
                }
                for engine_id, verdict in dict(self.engines).items()
            },
            "generated_at": self.generated_at,
            "receipt_sha256": self.receipt_sha256,
        }
        return payload


def load_inputs_document(path: str | Path) -> dict[str, Any]:
    """Load a metrics JSON document (``{"engines": {...}}`` or direct)."""
    location = Path(path)
    try:
        text = location.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"inputs file is not readable: {location}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"inputs file is not valid UTF-8: {location}: {exc}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"inputs file is not valid JSON: {location}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError("inputs root must be a JSON object")
    if "engines" in document:
        engines = document["engines"]
        if not isinstance(engines, Mapping):
            raise ValueError("inputs 'engines' must be an object")
        return dict(engines)
    return dict(document)


def _numeric_map(metrics: Any) -> dict[str, float] | None:
    """Validate metrics is a mapping; values validated per-field later."""
    if not isinstance(metrics, Mapping):
        return None
    return dict(metrics)


def evaluate_engine(engine_id: Any, metrics: Any) -> EngineGraduationVerdict:
    """Evaluate one engine; fail closed (never graduate on bad inputs)."""
    engine = str(engine_id) if isinstance(engine_id, str) else ""
    m = _numeric_map(metrics)
    if engine not in ENGINE_IDS:
        return EngineGraduationVerdict(
            engine_id=engine or "<unknown>",
            verdict="CONTINUE_PAPER",
            reasons=(f"unknown engine {engine!r}",),
        )
    if m is None:
        return EngineGraduationVerdict(
            engine_id=engine,
            verdict="CONTINUE_PAPER",
            reasons=("metrics must be an object",),
        )

    def num(name: str) -> float | None:
        return _finite(m.get(name))

    def invalid(name: str) -> bool:
        return num(name) is None

    if engine == "1A":
        submitted_min_opps = _finite(m.get("min_opps"))
        # Pin the floor at 20: metrics can only raise the bar, never
        # lower it below the spec minimum (zero-override rule).
        min_opps = max(MIN_1A_OPPS, submitted_min_opps) if submitted_min_opps is not None else MIN_1A_OPPS
        opps = num("verified_opportunities")
        days = num("days_observed")
        unrecovered = num("unrecovered_leg_failures")
        fill = num("fill_integrity")
        pnl = num("net_pnl_usd")
        required = ("verified_opportunities", "days_observed",
                    "unrecovered_leg_failures", "fill_integrity", "net_pnl_usd")
        if any(invalid(r) for r in required):
            return EngineGraduationVerdict(
                engine, "CONTINUE_PAPER",
                reasons=("invalid/missing required numeric fields (fail closed)",),
            )
        assert opps is not None and days is not None and unrecovered is not None
        assert fill is not None and pnl is not None
        if unrecovered > 0:
            return EngineGraduationVerdict(
                engine, "KILL_AND_REBUILD",
                reasons=("unrecovered_leg_failures > 0",),
            )
        sufficient = days >= 14 and opps >= min_opps
        if sufficient and (fill < 0.90 or pnl <= 0):
            return EngineGraduationVerdict(
                engine, "KILL_AND_REBUILD",
                reasons=(
                    "sufficient sample with fill_integrity < 0.90 or net_pnl_usd <= 0",
                ),
            )
        if sufficient and fill >= 0.90 and pnl > 0:
            return EngineGraduationVerdict(
                engine, "GRADUATE_LIVE", reasons=("all 1A thresholds met",)
            )
        return EngineGraduationVerdict(
            engine, "CONTINUE_PAPER",
            reasons=("insufficient days/opportunities",),
        )

    if engine == "1B":
        resolved = num("resolved_contracts")
        bss = num("bss")
        pnl = num("net_pnl_usd")
        if any(invalid(r) for r in ("resolved_contracts", "bss", "net_pnl_usd")):
            return EngineGraduationVerdict(
                engine, "CONTINUE_PAPER",
                reasons=("invalid/missing required numeric fields (fail closed)",),
            )
        assert resolved is not None and bss is not None and pnl is not None
        if resolved >= 40:
            if bss <= 0.02 or pnl <= 0:
                return EngineGraduationVerdict(
                    engine, "KILL_AND_REBUILD",
                    reasons=("resolved >= 40 with bss <= 0.02 or net_pnl_usd <= 0",),
                )
            return EngineGraduationVerdict(
                engine, "GRADUATE_LIVE", reasons=("all 1B thresholds met",)
            )
        return EngineGraduationVerdict(
            engine, "CONTINUE_PAPER", reasons=("resolved_contracts < 40",)
        )

    if engine == "2A":
        days = num("days_observed")
        ticks = num("hourly_ticks")
        yld = num("net_annualized_yield")
        liq = num("liquidations")
        dd = num("max_drawdown")
        if any(invalid(r) for r in ("days_observed", "hourly_ticks",
                                    "net_annualized_yield", "liquidations",
                                    "max_drawdown")):
            return EngineGraduationVerdict(
                engine, "CONTINUE_PAPER",
                reasons=("invalid/missing required numeric fields (fail closed)",),
            )
        assert days is not None and ticks is not None and yld is not None
        assert liq is not None and dd is not None
        if liq > 0 or dd >= 0.08:
            return EngineGraduationVerdict(
                engine, "KILL_AND_REBUILD",
                reasons=("liquidations > 0 or max_drawdown >= 0.08",),
            )
        sufficient = days >= 21 and ticks >= 500
        if sufficient and yld < 0.12:
            return EngineGraduationVerdict(
                engine, "KILL_AND_REBUILD",
                reasons=("sufficient sample with net_annualized_yield < 0.12",),
            )
        if sufficient and yld >= 0.12 and liq == 0 and dd < 0.08:
            return EngineGraduationVerdict(
                engine, "GRADUATE_LIVE", reasons=("all 2A thresholds met",)
            )
        return EngineGraduationVerdict(
            engine, "CONTINUE_PAPER", reasons=("otherwise",)
        )

    if engine == "2B":
        ci = num("replay_ci_low")
        trips = num("live_paper_round_trips")
        expectancy = num("net_expectancy")
        dd = num("max_drawdown")
        # replay_completed is a strict bool flag (non-bool is invalid).
        completed_raw = m.get("replay_completed")
        completed = completed_raw if isinstance(completed_raw, bool) else False
        if any(invalid(r) for r in ("replay_ci_low", "live_paper_round_trips",
                                    "net_expectancy", "max_drawdown")):
            return EngineGraduationVerdict(
                engine, "CONTINUE_PAPER",
                reasons=("invalid/missing required numeric fields (fail closed)",),
            )
        assert ci is not None and trips is not None and expectancy is not None
        assert dd is not None
        if dd >= 0.12:
            return EngineGraduationVerdict(
                engine, "KILL_AND_REBUILD",
                reasons=("max_drawdown >= 0.12",),
            )
        if completed and ci <= 0:
            return EngineGraduationVerdict(
                engine, "KILL_AND_REBUILD",
                reasons=("replay completed with replay_ci_low <= 0",),
            )
        if trips >= 25 and expectancy <= 0:
            return EngineGraduationVerdict(
                engine, "KILL_AND_REBUILD",
                reasons=("round_trips >= 25 with net_expectancy <= 0",),
            )
        if completed and ci > 0 and trips >= 25 and expectancy > 0 and 0.0 <= dd < 0.12:
            return EngineGraduationVerdict(
                engine, "GRADUATE_LIVE", reasons=("all 2B thresholds met",)
            )
        return EngineGraduationVerdict(
            engine, "CONTINUE_PAPER", reasons=("otherwise",)
        )

    # Engine 3
    events = num("replay_events")
    ci = num("replay_ci_low")
    trips = num("live_paper_round_trips")
    days = num("days_observed")
    slippage = num("slippage_bps")
    pnl = num("net_pnl_usd")
    if any(invalid(r) for r in ("replay_events", "replay_ci_low",
                                "live_paper_round_trips", "days_observed",
                                "slippage_bps", "net_pnl_usd")):
        return EngineGraduationVerdict(
            engine, "CONTINUE_PAPER",
            reasons=("invalid/missing required numeric fields (fail closed)",),
        )
    assert events is not None and ci is not None and trips is not None
    assert days is not None and slippage is not None and pnl is not None
    if events >= 100 and ci <= 0:
        return EngineGraduationVerdict(
            engine, "KILL_AND_REBUILD",
            reasons=("replay_events >= 100 with replay_ci_low <= 0",),
        )
    if trips >= 15 and days >= 21 and (pnl <= 0 or slippage > 25.0):
        return EngineGraduationVerdict(
            engine, "KILL_AND_REBUILD",
            reasons=(
                "round_trips >= 15 and days >= 21 with net_pnl_usd <= 0 "
                "or slippage_bps > 25",
            ),
        )
    if (
        events >= 100
        and ci > 0
        and trips >= 15
        and days >= 21
        and slippage <= 25.0
        and pnl > 0
    ):
        return EngineGraduationVerdict(
            engine, "GRADUATE_LIVE", reasons=("all engine-3 thresholds met",)
        )
    return EngineGraduationVerdict(
        engine, "CONTINUE_PAPER", reasons=("otherwise",)
    )


def evaluate_graduation_gate(
    engines: Any, *, generated_at: str | None = None
) -> GraduationGateReport:
    """Evaluate all 5 engines (missing engines stay CONTINUE_PAPER)."""
    if not isinstance(engines, Mapping):
        engines = {}
    verdicts: dict[str, EngineGraduationVerdict] = {}
    for engine in ENGINE_IDS:
        metrics: Any = engines.get(engine) if isinstance(engines, Mapping) else None
        if metrics is None:
            verdicts[engine] = EngineGraduationVerdict(
                engine, "CONTINUE_PAPER", reasons=("no metrics submitted",)
            )
        else:
            verdicts[engine] = evaluate_engine(engine, metrics)
    stamp = generated_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    return GraduationGateReport(engines=verdicts, generated_at=stamp)


def render_markdown(report: GraduationGateReport) -> str:
    """Deterministic Markdown summary with the canonical receipt hash."""
    lines = [
        "# Wave 7 — Graduation Gate Report",
        "",
        f"- generated_at: `{report.generated_at}`",
        f"- receipt_sha256: `{report.receipt_sha256}`",
        "",
        "| Engine | Verdict | Reasons |",
        "| --- | --- | --- |",
    ]
    for engine in ENGINE_IDS:
        verdict = report.engines[engine]
        reasons = "; ".join(verdict.reasons) or "-"
        lines.append(f"| {engine} | {verdict.verdict} | {reasons} |")
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Evaluate the 5 engines against the SPEC-W7-06 graduation "
            "thresholds. Read-only; no manual override."
        )
    )
    parser.add_argument("--inputs", required=True, help="Metrics JSON document")
    parser.add_argument("--output-json", default=None)
    parser.add_argument("--output-md", default=None)
    parser.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--override", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Zero override: refuse before reading any evidence.
    if args.force or args.override:
        print(
            "[graduation-gate] BLOCKED: --force/--override is forbidden (SPEC-W7-06). "
            "No manual override may move a graduation verdict.",
            file=sys.stderr,
        )
        return 2
    try:
        engines = load_inputs_document(args.inputs)
    except ValueError as exc:
        print(f"[graduation-gate] BLOCKED: unreadable input: {exc}", file=sys.stderr)
        return 2
    report = evaluate_graduation_gate(engines)
    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if args.output_md:
        Path(args.output_md).write_text(render_markdown(report), encoding="utf-8")
    print(f"[graduation-gate] receipt_sha256={report.receipt_sha256}")
    for engine in ENGINE_IDS:
        verdict = report.engines[engine]
        print(f"  {engine}: {verdict.verdict}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
