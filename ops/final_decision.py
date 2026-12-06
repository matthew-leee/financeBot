"""Pure Wave 6 go/no-go decision gate (SPEC-W6-04).

Consumes the pre-registered forward-paper report, the final causal ablation
report, and the Wave 1-6 reviewer gates, then emits exactly one verdict:

* ``PROMOTE``      - eligibility only; this module never toggles live trading.
* ``STAY_SOAK``    - not enough fills, or the confidence interval is not positive.
* ``KILL_CRITERIA``- enough reconciled fills with non-positive expectancy.
* ``BLOCKED``      - missing/invalid evidence, failed hashes, reconciliation gap,
                     reviewer failure, commit mismatch, or a real-capital path.

The function is pure and deterministic.  The CLI is read-only and has no
manual override: ``--force`` is accepted only so it can be refused with exit
code 2, matching ``ops/deploy_gate.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

# Running ``python ops/final_decision.py`` puts ``ops/`` on sys.path, not the
# repo root. Add the root once so the documented CLI form can import ``src``.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.venues.forward_paper import (
    DEFAULT_MIN_ADDITIONAL_FILLS,
    INITIAL_W6_BASELINE_COMMIT,
    INITIAL_W6_WINDOW_END,
    INITIAL_W6_WINDOW_START,
    ForwardPaperReport,
    build_initial_w6_forward_paper_report,
    load_forward_paper_report,
    verify_forward_report_hash,
    verify_preregistration_hash,
)

__all__ = [
    "VALID_VERDICTS",
    "REQUIRED_WAVES",
    "FinalDecisionRecord",
    "evaluate_final_decision",
    "render_decision_markdown",
    "build_initial_w6_decision_record",
    "load_decision_record",
    "build_parser",
    "main",
]

VALID_VERDICTS = frozenset({"PROMOTE", "STAY_SOAK", "KILL_CRITERIA", "BLOCKED"})
REQUIRED_WAVES = ("W1", "W2", "W3", "W4", "W5", "W6")
_WAVE_STATUSES = frozenset({"PASS", "PENDING", "FAIL"})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DECISION_MARKER = "final-decision-record-json"
_MARKER_RE = re.compile(
    r"<!--\s*" + _DECISION_MARKER + r"\s*\n(?P<payload>.*?)\n\s*-->",
    re.DOTALL,
)
_REQUIRED_DECISION_KEYS = frozenset(
    {
        "verdict",
        "git_commit",
        "ablation_report_sha256",
        "forward_report_sha256",
        "pre_reg_sha256",
        "decision_sha256",
        "fill_count",
        "min_additional_fills",
        "wave_reviewer_gates",
        "reasons",
    }
)


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.fullmatch(value.strip()))


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value.strip()))


def _commits_match(left: Any, right: Any) -> bool:
    if not (_is_sha(left) and _is_sha(right)):
        return False
    a = str(left).strip().lower()
    b = str(right).strip().lower()
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 7 and longer.startswith(shorter)


def _finite_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


_ABLATION_VOLATILE_FIELDS = frozenset(
    {"generated_at", "run_id", "reproducibility_sha256"}
)


def _ablation_hashes(document: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(simple_canonical, w6_03_canonical)`` ablation hashes.

    SPEC-W6-03's producer excludes ``generated_at`` / ``run_id`` (and the hash
    field itself) and serialises with ``ensure_ascii=False``.  The simpler
    canonical form excludes only the hash field.  Both are checked so the gate
    integrates with the real producer while remaining strict about substantive
    field tampering.
    """
    without_hash = {
        str(key): value
        for key, value in document.items()
        if str(key) != "reproducibility_sha256"
    }
    simple = _sha256(without_hash)
    w6_payload = {
        key: value
        for key, value in without_hash.items()
        if key not in _ABLATION_VOLATILE_FIELDS
    }
    w6_canonical = json.dumps(
        w6_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return simple, hashlib.sha256(w6_canonical.encode("utf-8")).hexdigest()


def _validated_ablation_hash(
    document: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    """Return ``(canonical_hash, error)`` for an ablation report.

    A report that carries ``reproducibility_sha256`` must have a 64-hex value
    that matches one of the accepted canonical JSON forms.  A report without
    the field is hashed with the SPEC-W6-03 canonical form, so the caller still
    has a stable digest to compare against the decision record.
    """
    try:
        simple, w6_03 = _ablation_hashes(document)
        if "reproducibility_sha256" in document:
            reported = document.get("reproducibility_sha256")
            if not _is_sha256(reported):
                return (
                    None,
                    "ablation_report reproducibility_sha256 is not a 64-hex SHA-256",
                )
            digest = str(reported).strip().lower()
            if digest not in {simple, w6_03}:
                return (
                    None,
                    "ablation_report reproducibility_sha256 does not match its canonical JSON",
                )
            return digest, None
        return w6_03, None
    except (TypeError, ValueError) as exc:
        return None, f"ablation_report is not canonically hashable: {exc}"


def _gate_note(entry: Any, status: str) -> str:
    if isinstance(entry, Mapping):
        note = str(entry.get("note") or "").strip()
        commit = entry.get("commit") or entry.get("git_commit")
        if commit:
            note = f"{note} @ {commit}".strip()
        if note:
            return note
    return f"reviewer gate {status}"


def _normalize_wave_gates(
    value: Any,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    blockers: list[str] = []
    raw_entries: dict[str, Any] = {}
    if isinstance(value, Mapping):
        for wave in REQUIRED_WAVES:
            if wave in value:
                raw_entries[wave] = value[wave]
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            if not isinstance(item, Mapping):
                blockers.append(f"wave_reviewer_gates[{index}] is not an object")
                continue
            wave = item.get("wave")
            if wave not in REQUIRED_WAVES:
                blockers.append(f"wave_reviewer_gates[{index}] has invalid wave {wave!r}")
                continue
            if wave in raw_entries:
                blockers.append(f"wave_reviewer_gates contains duplicate {wave}")
                continue
            raw_entries[wave] = item
    else:
        return {}, {}, ["wave_reviewer_gates must be a mapping or a list of gate objects"]

    statuses: dict[str, str] = {}
    notes: dict[str, str] = {}
    for wave in REQUIRED_WAVES:
        if wave not in raw_entries:
            statuses[wave] = "MISSING"
            notes[wave] = "no reviewer gate recorded"
            blockers.append(f"wave_reviewer_gate_missing:{wave}")
            continue
        entry = raw_entries[wave]
        if isinstance(entry, Mapping):
            status_value = entry.get("status")
        else:
            status_value = entry
        status = str(status_value).strip().upper() if status_value is not None else ""
        if status not in _WAVE_STATUSES:
            statuses[wave] = "INVALID"
            notes[wave] = _gate_note(entry, "INVALID")
            blockers.append(
                f"wave_reviewer_gate_invalid:{wave}={status_value!r}"
            )
            continue
        statuses[wave] = status
        notes[wave] = _gate_note(entry, status)
    for wave in REQUIRED_WAVES:
        if statuses.get(wave) == "FAIL":
            blockers.append(f"wave_reviewer_gate_FAIL:{wave}")
    return statuses, notes, blockers


def _decision_payload(record: FinalDecisionRecord) -> dict[str, Any]:
    return {
        "verdict": record.verdict,
        "reasons": list(record.reasons),
        "git_commit": record.git_commit,
        "ablation_report_sha256": record.ablation_report_sha256,
        "forward_report_sha256": record.forward_report_sha256,
        "pre_reg_sha256": record.pre_reg_sha256,
        "fill_count": record.fill_count,
        "min_additional_fills": record.min_additional_fills,
        "wave_reviewer_gates": dict(record.wave_reviewer_gates),
        "max_drawdown_pct": record.max_drawdown_pct,
        "net_expectancy_bps": record.net_expectancy_bps,
        "ci_95_low_bps": record.ci_95_low_bps,
        "real_capital_path_detected": record.real_capital_path_detected,
        "window_start": record.window_start,
        "window_end": record.window_end,
        "wave_gate_notes": dict(record.wave_gate_notes),
    }


@dataclass(frozen=True)
class FinalDecisionRecord:
    """Immutable, hash-protected verdict; it never performs a live action."""

    verdict: str
    reasons: tuple[str, ...]
    git_commit: str
    ablation_report_sha256: str
    forward_report_sha256: str
    pre_reg_sha256: str
    fill_count: int
    min_additional_fills: int
    wave_reviewer_gates: Mapping[str, str] = field(default_factory=dict)
    decision_sha256: str = ""
    max_drawdown_pct: float = 0.0
    net_expectancy_bps: float | None = None
    ci_95_low_bps: float | None = None
    real_capital_path_detected: bool = False
    window_start: str = ""
    window_end: str = ""
    wave_gate_notes: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.verdict not in VALID_VERDICTS:
            raise ValueError(f"invalid verdict: {self.verdict!r}")
        object.__setattr__(self, "reasons", tuple(str(reason) for reason in self.reasons))
        if not isinstance(self.git_commit, str):
            raise ValueError("git_commit must be a string.")
        object.__setattr__(self, "git_commit", self.git_commit.strip())
        if self.git_commit and not _is_sha(self.git_commit):
            raise ValueError("git_commit must be a 7-64 character hexadecimal SHA.")
        for name in (
            "ablation_report_sha256",
            "forward_report_sha256",
            "pre_reg_sha256",
        ):
            value = getattr(self, name)
            if value and not _is_sha256(value):
                raise ValueError(f"{name} must be a 64-character hexadecimal SHA-256.")
            object.__setattr__(self, name, str(value or "").strip().lower())
        if isinstance(self.fill_count, bool) or not isinstance(self.fill_count, int):
            raise ValueError("fill_count must be an integer.")
        if self.fill_count < 0:
            raise ValueError("fill_count must be >= 0.")
        if isinstance(self.min_additional_fills, bool) or not isinstance(
            self.min_additional_fills, int
        ):
            raise ValueError("min_additional_fills must be an integer.")
        if self.min_additional_fills < 1:
            raise ValueError("min_additional_fills must be >= 1.")
        if not isinstance(self.wave_reviewer_gates, Mapping):
            raise ValueError("wave_reviewer_gates must be a mapping.")
        object.__setattr__(
            self,
            "wave_reviewer_gates",
            MappingProxyType(
                {str(key): str(value) for key, value in self.wave_reviewer_gates.items()}
            ),
        )
        if not isinstance(self.wave_gate_notes, Mapping):
            raise ValueError("wave_gate_notes must be a mapping.")
        object.__setattr__(
            self,
            "wave_gate_notes",
            MappingProxyType(
                {str(key): str(value) for key, value in self.wave_gate_notes.items()}
            ),
        )
        drawdown = _finite_or_none(self.max_drawdown_pct)
        if drawdown is None or drawdown < 0.0:
            raise ValueError("max_drawdown_pct must be a finite non-negative number.")
        object.__setattr__(self, "max_drawdown_pct", drawdown)
        for name in ("net_expectancy_bps", "ci_95_low_bps"):
            value = getattr(self, name)
            if value is not None:
                number = _finite_or_none(value)
                if number is None:
                    raise ValueError(f"{name} must be finite or None.")
                object.__setattr__(self, name, number)
        if not isinstance(self.real_capital_path_detected, bool):
            raise ValueError("real_capital_path_detected must be a boolean.")
        if not isinstance(self.window_start, str) or not isinstance(self.window_end, str):
            raise ValueError("window_start/window_end must be strings.")
        digest = str(self.decision_sha256 or "").strip()
        if digest and not _is_sha256(digest):
            raise ValueError("decision_sha256 must be a 64-character hexadecimal SHA-256.")
        if not digest:
            digest = _sha256(_decision_payload(self))
        object.__setattr__(self, "decision_sha256", digest.lower())

    def to_dict(self) -> dict[str, Any]:
        payload = _decision_payload(self)
        payload["decision_sha256"] = self.decision_sha256
        return payload


def _record(
    *,
    verdict: str,
    reasons: list[str],
    forward_commit: str,
    ablation_commit: str,
    ablation_hash: str,
    forward_hash: str,
    pre_reg_hash: str,
    fill_count: int,
    min_additional_fills: int,
    gates: dict[str, str],
    notes: dict[str, str],
    max_drawdown_pct: float,
    net_expectancy_bps: float | None,
    ci_95_low_bps: float | None,
    real_capital_path_detected: bool,
    window_start: str,
    window_end: str,
) -> FinalDecisionRecord:
    commit = forward_commit if _is_sha(forward_commit) else (
        ablation_commit if _is_sha(ablation_commit) else ""
    )
    return FinalDecisionRecord(
        verdict=verdict,
        reasons=tuple(dict.fromkeys(reasons)) if reasons else (verdict,),
        git_commit=commit,
        ablation_report_sha256=ablation_hash if _is_sha256(ablation_hash) else "",
        forward_report_sha256=forward_hash if _is_sha256(forward_hash) else "",
        pre_reg_sha256=pre_reg_hash if _is_sha256(pre_reg_hash) else "",
        fill_count=fill_count,
        min_additional_fills=min_additional_fills,
        wave_reviewer_gates=dict(gates),
        max_drawdown_pct=max_drawdown_pct,
        net_expectancy_bps=net_expectancy_bps,
        ci_95_low_bps=ci_95_low_bps,
        real_capital_path_detected=bool(real_capital_path_detected),
        window_start=window_start,
        window_end=window_end,
        wave_gate_notes=dict(notes),
    )


def evaluate_final_decision(
    forward_report: ForwardPaperReport,
    ablation_report: Mapping[str, Any],
    wave_reviewer_gates: Any,
    *,
    expected_git_commit: str | None = None,
    expected_ablation_sha256: str | None = None,
    expected_forward_sha256: str | None = None,
    real_capital_path_detected: bool = False,
) -> FinalDecisionRecord:
    """Pure, fail-closed verdict over frozen evidence; never mutates inputs."""
    blockers: list[str] = []

    forward_ok = isinstance(forward_report, ForwardPaperReport)
    prereg = forward_report.preregistration if forward_ok else None
    forward_commit = prereg.git_commit if prereg is not None else ""
    forward_hash = forward_report.report_sha256 if forward_ok else ""
    pre_reg_hash = prereg.pre_reg_sha256 if prereg is not None else ""
    fill_count = forward_report.fill_count if forward_ok else 0
    min_additional_fills = (
        prereg.min_additional_fills if prereg is not None else DEFAULT_MIN_ADDITIONAL_FILLS
    )
    max_drawdown_pct = (
        forward_report.max_drawdown_pct if forward_ok else 0.0
    )
    drawdown_budget = (
        prereg.max_drawdown_budget_pct
        if prereg is not None
        else 0.0
    )
    net_expectancy = forward_report.net_expectancy_bps if forward_ok else None
    ci_low = forward_report.ci_95_low_bps if forward_ok else None
    window_start = prereg.window_start if prereg is not None else ""
    window_end = prereg.window_end if prereg is not None else ""

    # 1. Forward report presence and both hashes.
    if not forward_ok:
        blockers.append("forward_report is missing or not a ForwardPaperReport")
    else:
        if not verify_preregistration_hash(prereg):
            blockers.append("forward report pre-registration hash verification failed")
        if not verify_forward_report_hash(forward_report):
            blockers.append("forward report hash verification failed")

        derived_reconciled = (
            forward_report.unreconciled_count == 0
            and len(forward_report.reconciliation_gaps) == 0
        )
        if not forward_report.reconciled:
            blockers.append(
                "forward report reconciliation is not clean "
                f"(unreconciled_count={forward_report.unreconciled_count}, "
                f"gaps={list(forward_report.reconciliation_gaps)})"
            )
        elif not derived_reconciled:
            blockers.append(
                "forward report reconciled=true contradicts its unreconciled "
                "count/integrity gaps"
            )
        expected_fill_gate = fill_count >= min_additional_fills
        if forward_report.fill_gate_passed != expected_fill_gate:
            blockers.append(
                "forward report fill_gate_passed contradicts fill_count/min_additional_fills"
            )
        expected_drawdown_gate = max_drawdown_pct <= drawdown_budget
        if forward_report.drawdown_gate_passed != expected_drawdown_gate:
            blockers.append(
                "forward report drawdown_gate_passed contradicts max_drawdown_pct/budget"
            )

    # 2. Ablation report validity and canonical hash.
    ablation_ok = isinstance(ablation_report, Mapping)
    ablation_commit = ""
    ablation_hash = ""
    if not ablation_ok:
        blockers.append("ablation_report is missing or not an object")
    else:
        raw_commit = ablation_report.get("git_commit")
        if not _is_sha(raw_commit):
            blockers.append(
                f"ablation_report git_commit is missing or invalid: {raw_commit!r}"
            )
        else:
            ablation_commit = str(raw_commit).strip()
        computed, hash_error = _validated_ablation_hash(ablation_report)
        if hash_error is not None:
            blockers.append(hash_error)
        else:
            ablation_hash = str(computed)

    # 3. Wave reviewer gates: complete, valid, and zero FAIL.
    gates, notes, gate_blockers = _normalize_wave_gates(wave_reviewer_gates)
    blockers.extend(gate_blockers)

    def finish(verdict: str, reasons: list[str]) -> FinalDecisionRecord:
        """Build one record with the already-validated context."""
        return _record(
            verdict=verdict,
            reasons=reasons,
            forward_commit=forward_commit,
            ablation_commit=ablation_commit,
            ablation_hash=ablation_hash,
            forward_hash=forward_hash,
            pre_reg_hash=pre_reg_hash,
            fill_count=fill_count,
            min_additional_fills=min_additional_fills,
            gates=gates,
            notes=notes,
            max_drawdown_pct=max_drawdown_pct,
            net_expectancy_bps=net_expectancy,
            ci_95_low_bps=ci_low,
            real_capital_path_detected=bool(real_capital_path_detected),
            window_start=window_start,
            window_end=window_end,
        )

    # 4. Commit identity across evidence and optional expectations.
    if (
        _is_sha(forward_commit)
        and _is_sha(ablation_commit)
        and not _commits_match(forward_commit, ablation_commit)
    ):
        blockers.append(
            "commit mismatch between forward report and ablation report "
            f"({forward_commit} vs {ablation_commit})"
        )
    if expected_git_commit is not None:
        if not _is_sha(expected_git_commit):
            blockers.append(
                f"expected_git_commit is not a valid commit SHA: {expected_git_commit!r}"
            )
        else:
            for label, actual in (
                ("forward report", forward_commit),
                ("ablation report", ablation_commit),
            ):
                if _is_sha(actual) and not _commits_match(actual, expected_git_commit):
                    blockers.append(
                        f"expected_git_commit mismatch for {label} "
                        f"({actual} vs {expected_git_commit})"
                    )

    if expected_forward_sha256 is not None:
        if not _is_sha256(expected_forward_sha256) or not _is_sha256(forward_hash):
            blockers.append(
                "expected_forward_sha256 or forward report hash is not a 64-hex SHA-256"
            )
        elif str(expected_forward_sha256).strip().lower() != forward_hash.lower():
            blockers.append("expected_forward_sha256 does not match the forward report hash")

    if expected_ablation_sha256 is not None:
        if not _is_sha256(expected_ablation_sha256) or not _is_sha256(ablation_hash):
            blockers.append(
                "expected_ablation_sha256 is not a 64-hex SHA-256 or the ablation hash is missing"
            )
        elif str(expected_ablation_sha256).strip().lower() != ablation_hash.lower():
            blockers.append("expected_ablation_sha256 does not match the ablation report hash")

    # 5. Explicit fail-closed vetoes.
    if real_capital_path_detected:
        blockers.append("real_capital_path_detected is truthy")
    if forward_ok and max_drawdown_pct > drawdown_budget:
        blockers.append(
            f"max_drawdown_pct={max_drawdown_pct} exceeds the pre-registered "
            f"budget {drawdown_budget}"
        )

    if blockers:
        return finish("BLOCKED", blockers)

    # 6. Fill gate: the committed initial state is honestly 0 / 100.
    if fill_count < min_additional_fills:
        soak_reasons = [
            f"forward fills {fill_count} / {min_additional_fills}: minimum not "
            "reached; remain in STAY_SOAK"
        ]
        if gates.get("W6") == "PENDING":
            soak_reasons.append(
                "Wave 6 closure gate is PENDING; STAY_SOAK is required"
            )
        return finish("STAY_SOAK", soak_reasons)

    # 7. Sufficient fills: require a real expectancy and confidence interval.
    if net_expectancy is None:
        return finish(
            "BLOCKED",
            [
                f"forward fills {fill_count} / {min_additional_fills} reached, "
                "but net_expectancy_bps is None"
            ],
        )
    if net_expectancy <= prereg.kill_expectancy_threshold_bps:
        return finish(
            "KILL_CRITERIA",
            [
                f"net_expectancy_bps={net_expectancy:.6f} <= kill threshold "
                f"{prereg.kill_expectancy_threshold_bps}: the price-model thesis "
                "is dead; rebuild the signal per OPERATIONS.md section 7"
            ],
        )
    if ci_low is None or ci_low <= 0.0:
        return finish(
            "STAY_SOAK",
            [
                f"positive point estimate ({net_expectancy:.6f} bps) but the "
                f"day-blocked 95% CI lower bound is {ci_low}; remain in STAY_SOAK"
            ],
        )

    not_pass = [wave for wave in REQUIRED_WAVES if gates.get(wave) != "PASS"]
    if not_pass:
        return finish(
            "BLOCKED",
            [
                "cannot PROMOTE until every Wave 1-6 reviewer gate is PASS; "
                f"not PASS: {', '.join(not_pass)}"
            ],
        )

    return finish(
        "PROMOTE",
        [
            "all Wave 1-6 reviewer gates PASS; fill gate, reconciliation, "
            "expectancy, CI, and drawdown checks pass",
            "eligibility only: this record never toggles live trading, signs an "
            "order, or moves real capital",
        ],
    )


def _format_optional_bps(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.6f} bps"


def render_decision_markdown(record: FinalDecisionRecord) -> str:
    """Deterministic Markdown with an embedded canonical decision JSON block."""
    if not isinstance(record, FinalDecisionRecord):
        raise ValueError("record must be a FinalDecisionRecord.")
    metadata = _canonical_json(record.to_dict())
    lines = [
        "# Wave 6 — Final Go/No-Go Decision",
        "",
        "<!-- " + _DECISION_MARKER,
        metadata,
        "-->",
        "",
        f"## Verdict: **{record.verdict}**",
        "",
        "## Inputs and hashes",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| git_commit | `{record.git_commit}` |",
        f"| ablation_report_sha256 | `{record.ablation_report_sha256}` |",
        f"| forward_report_sha256 | `{record.forward_report_sha256}` |",
        f"| pre_reg_sha256 | `{record.pre_reg_sha256}` |",
        f"| decision_sha256 | `{record.decision_sha256}` |",
        f"| window_start | `{record.window_start}` |",
        f"| window_end | `{record.window_end}` |",
        f"| fill_count | `{record.fill_count}` |",
        f"| min_additional_fills | `{record.min_additional_fills}` |",
        f"| max_drawdown_pct | `{record.max_drawdown_pct}` |",
        f"| net_expectancy_bps | `{_format_optional_bps(record.net_expectancy_bps)}` |",
        f"| ci_95_low_bps | `{_format_optional_bps(record.ci_95_low_bps)}` |",
        f"| real_capital_path_detected | `{str(record.real_capital_path_detected).lower()}` |",
        "",
        "## Wave 1-6 reviewer gates",
        "",
        "| Wave | Status | Evidence |",
        "| --- | --- | --- |",
    ]
    for wave in REQUIRED_WAVES:
        status = record.wave_reviewer_gates.get(wave, "MISSING")
        note = record.wave_gate_notes.get(wave, "no reviewer gate recorded")
        lines.append(f"| {wave} | {status} | {note} |")
    lines.extend(["", "## Decision reasons", ""])
    for reason in record.reasons:
        lines.append(f"- {reason}")

    lines.extend(["", "## What remains unproven", ""])
    if record.verdict == "PROMOTE":
        lines.extend(
            [
                "- PROMOTE declares eligibility only. It does not execute a live toggle, "
                "place an order, or prove future profitability.",
                "- The forward-paper window is short relative to market-regime change; "
                "live results can still differ from the pre-registered sample.",
            ]
        )
    elif record.verdict == "KILL_CRITERIA":
        lines.extend(
            [
                "- The price-model thesis is declared dead at the pre-registered "
                "threshold; any replacement signal is unproven until it is built and "
                "forward-papered.",
                "- No live trading change is authorized by this record.",
            ]
        )
    elif record.verdict == "STAY_SOAK":
        lines.extend(
            [
                f"- Only {record.fill_count} / {record.min_additional_fills} live "
                "forward fills are recorded; the pre-registered sample is not complete.",
                "- No profitability or statistically significant edge is claimed while "
                "the strategy remains in soak.",
                "- Polymarket and Hyperliquid figures, when present, are paper-only and "
                "are not real-capital evidence.",
            ]
        )
    else:
        lines.extend(
            [
                "- The evidence set is incomplete or inconsistent, so no economic "
                "conclusion is available.",
                "- No promotion, kill, or live-trading action is authorized until every "
                "blocked input is repaired and independently reviewed.",
            ]
        )
    lines.append("")
    return "\n".join(lines)


def _initial_ablation_stub() -> dict[str, Any]:
    """Honest baseline metadata; SPEC-W6-03 evidence is not claimed before it exists."""
    stub: dict[str, Any] = {
        "schema_version": 1,
        "spec": "SPEC-W6-03",
        "status": "not_yet_generated",
        "git_commit": INITIAL_W6_BASELINE_COMMIT,
        "git_dirty": False,
        "window": {
            "start": INITIAL_W6_WINDOW_START,
            "end": INITIAL_W6_WINDOW_END,
        },
        "variants": {},
        "paired_comparisons": {},
        "what_remains_unproven": [
            "The four-way causal ablation has not been generated at this baseline.",
            "No V0..V3 paired delta, cost model, or SGOV split is claimed here.",
        ],
        "note": (
            "Baseline metadata stub pinned to the clean Batch 1 commit; replace it "
            "with the SPEC-W6-03 report before any PROMOTE decision."
        ),
    }
    _simple, canonical = _ablation_hashes(stub)
    stub["reproducibility_sha256"] = canonical
    return stub


def build_initial_w6_decision_record() -> FinalDecisionRecord:
    """Honest committed initial state: STAY_SOAK at 0 / 100 forward fills."""
    wave_gates = {
        "W1": {"status": "PASS", "commit": "efa0c91", "note": "Wave 1 closure gate"},
        "W2": {"status": "PASS", "commit": "acf3302", "note": "Wave 2 closure gate"},
        "W3": {"status": "PASS", "commit": "05ec15f", "note": "Wave 3 closure gate"},
        "W4": {"status": "PASS", "commit": "2fead7b", "note": "Wave 4 closure gate"},
        "W5": {"status": "PASS", "commit": "8e63db1", "note": "Wave 5 closure gate"},
        "W6": {
            "status": "PENDING",
            "note": (
                "SPEC-W6-01 @ fc10deb PASS; SPEC-W6-02 @ f2e01a3 PASS; "
                "SPEC-W6-03..05 pending closure gate"
            ),
        },
    }
    return evaluate_final_decision(
        build_initial_w6_forward_paper_report(),
        _initial_ablation_stub(),
        wave_gates,
    )


def _parse_decision_markdown(text: str) -> dict[str, Any]:
    match = _MARKER_RE.search(text)
    if match is None:
        raise ValueError(
            "decision markdown does not contain a final-decision-record-json block"
        )
    try:
        document = json.loads(match.group("payload"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"decision record block is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError("decision record block root must be a JSON object.")
    return document


def load_decision_record(path: str | Path) -> dict[str, Any]:
    """Read a ``.json`` decision record or a ``.md`` record with its JSON block."""
    record_path = Path(path)
    try:
        text = record_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"decision record is not readable: {record_path}: {exc}") from exc

    if record_path.suffix.lower() == ".md" or _DECISION_MARKER in text:
        document = _parse_decision_markdown(text)
    else:
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"decision record is not valid JSON: {record_path}: {exc}"
            ) from exc
        if not isinstance(document, dict):
            raise ValueError("decision record root must be a JSON object.")

    missing = _REQUIRED_DECISION_KEYS - set(document)
    if missing:
        raise ValueError(
            f"decision record is missing required keys: {sorted(missing)}"
        )
    if not isinstance(document.get("reasons"), list):
        raise ValueError("decision record reasons must be a list.")
    if not isinstance(document.get("wave_reviewer_gates"), Mapping):
        raise ValueError("decision record wave_reviewer_gates must be an object.")
    return document


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read the pre-registered forward-paper report, final ablation report, "
            "and Wave 1-6 reviewer gates; emit one deterministic verdict. "
            "Read-only; no manual override."
        )
    )
    parser.add_argument("--forward-report", required=True, help="Forward-paper JSON report")
    parser.add_argument("--ablation-report", required=True, help="Final ablation JSON report")
    parser.add_argument("--wave-gates", required=True, help="Wave gate JSON mapping/list")
    parser.add_argument("--expected-commit", default=None)
    parser.add_argument("--output-json", default=None)
    parser.add_argument(
        "--print-markdown",
        action="store_true",
        help="Print the deterministic Markdown decision record.",
    )
    parser.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    return parser


def _load_json_document(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # SPEC-W6-04: no override exists.  Refuse before reading any evidence.
    if args.force:
        print(
            "[final-decision] BLOCKED: --force is forbidden (SPEC-W6-04). "
            "No manual override may move a Wave 6 go/no-go verdict.",
            file=sys.stderr,
        )
        return 2

    try:
        forward_report = load_forward_paper_report(args.forward_report)
        ablation_report = _load_json_document(args.ablation_report)
        wave_gates = _load_json_document(args.wave_gates)
    except (
        OSError,
        TypeError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(f"[final-decision] BLOCKED: unreadable input: {exc}", file=sys.stderr)
        return 2

    record = evaluate_final_decision(
        forward_report,
        ablation_report,
        wave_gates,
        expected_git_commit=args.expected_commit,
    )

    if args.output_json:
        Path(args.output_json).write_text(
            json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if args.print_markdown:
        print(render_decision_markdown(record), end="")
    else:
        print(f"[final-decision] {record.verdict}")
        for reason in record.reasons:
            print(f"  - {reason}")

    return 0 if record.verdict in {"PROMOTE", "STAY_SOAK"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
