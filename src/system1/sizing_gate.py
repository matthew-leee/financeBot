"""Locked entry size modulation gate for System 1 (SPEC-W5-03).

The multiplier is locked at ``1.0x`` until a fresh, matching, out-of-sample
calibration report passes :func:`src.system1.calibration.passes_calibration_gate`.
Exits are never modulated.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Literal

from .calibration import CalibrationReport, passes_calibration_gate
from .rubrics import DECISION_MIN_PROB


def compute_entry_size_multiplier(
    *,
    rubric_id: str,
    model_id: str,
    p_best: float,
    calibration_report: CalibrationReport | None,
    now: datetime,
    is_exit: bool = False,
    max_age_days: int = 30,
    mode: Literal["paper_tournament", "live"] | None = None,
) -> float:
    """Return the locked ``1.0x`` unless a fresh passing report unlocks it.

    ``mode=None`` (default) preserves the Wave 5 legacy calibration gate.
    ``mode="paper_tournament"`` / ``mode="live"`` selects the SPEC-W7-05
    offensive gate (``ECE <= 0.08``, ``P(BSS > 0) >= 0.90``,
    ``n >= 60`` / ``n >= 100``).  Exits are unconditionally ``1.0x`` in
    every mode; any invalid input fails closed to ``1.0x``.
    """
    if bool(is_exit):
        return 1.0
    if calibration_report is None:
        return 1.0
    if not isinstance(calibration_report, CalibrationReport):
        return 1.0
    try:
        passed, _ = passes_calibration_gate(calibration_report, mode=mode)
    except Exception:
        return 1.0
    if not passed:
        return 1.0
    if calibration_report.rubric_id != rubric_id or calibration_report.model_id != model_id:
        return 1.0
    if isinstance(p_best, bool) or not isinstance(p_best, (int, float)) or not math.isfinite(float(p_best)):
        return 1.0
    p_value = float(p_best)
    if not (0.0 <= p_value <= 1.0):
        return 1.0
    kappa = calibration_report.kappa
    if isinstance(kappa, bool) or not isinstance(kappa, (int, float)) or not math.isfinite(float(kappa)):
        return 1.0
    if not isinstance(now, datetime):
        return 1.0
    if now.tzinfo is None or now.utcoffset() is None:
        return 1.0
    generated = calibration_report.generated_at
    if not isinstance(generated, datetime):
        return 1.0
    if generated.tzinfo is None or generated.utcoffset() is None:
        return 1.0
    if isinstance(max_age_days, bool) or not isinstance(max_age_days, int) or max_age_days < 0:
        return 1.0
    age_days = max_age_days
    try:
        now_utc = now.astimezone(timezone.utc)
        gen_utc = generated.astimezone(timezone.utc)
    except Exception:
        return 1.0
    if now_utc < gen_utc:
        return 1.0
    if (now_utc - gen_utc) > timedelta(days=age_days):
        return 1.0
    raw = 1.0 + float(kappa) * (p_value - DECISION_MIN_PROB)
    if not math.isfinite(raw):
        return 1.0
    return float(min(1.5, max(0.5, raw)))


__all__ = ["compute_entry_size_multiplier"]
