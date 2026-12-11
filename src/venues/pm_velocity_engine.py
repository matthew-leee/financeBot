"""Probability shrinkage & Brier-optimal kappa learning for Polymarket (SPEC-W7-02).

Stripped of unused shadow engines (PmVelocityEngine / E3 lag sniper / E5 maker
shadow had zero production callers and contained incremental-kappa wipe and
edge-floor bugs). Retains the verified active primitives used by the runner.
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Sequence
from typing import Any

PM_VELOCITY_ENGINE_VERSION = "1.0.0"
DEFAULT_KAPPA = 0.30


def _finite_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    return number


def shrink_probability(
    p_mkt: float, p_model: float, kappa: float = DEFAULT_KAPPA
) -> float:
    """``p_mkt + kappa * (p_model - p_mkt)`` clipped to [0, 1]."""
    pm = _finite_number(p_mkt, "p_mkt")
    pmod = _finite_number(p_model, "p_model")
    k = _finite_number(kappa, "kappa")
    if not 0.0 <= pm <= 1.0 or not 0.0 <= pmod <= 1.0:
        raise ValueError("probabilities must be in [0, 1]")
    if not 0.0 <= k <= 1.0:
        raise ValueError("kappa must be in [0, 1]")
    return min(1.0, max(0.0, pm + k * (pmod - pm)))


def learn_kappa_from_resolved(
    resolved: Sequence[Any],
    *,
    initial_kappa: float = DEFAULT_KAPPA,
) -> float:
    """Brier-optimal kappa clipped to [0, 1]; no signal keeps initial."""
    k0 = _finite_number(initial_kappa, "initial_kappa")
    if not 0.0 <= k0 <= 1.0:
        raise ValueError("initial_kappa must be in [0, 1]")
    if resolved is None or isinstance(resolved, (str, bytes)):
        raise ValueError("resolved must be a sequence")
    items = list(resolved)
    if not items:
        return k0
    numerator = 0.0
    denominator = 0.0
    for item in items:
        if isinstance(item, dict):
            p_mkt = item.get("p_mkt", item.get("market_prob", item.get("market_prob_at_entry")))
            p_model = item.get("p_model", item.get("model_prob"))
            outcome = item.get("outcome", item.get("y"))
        else:
            p_mkt = getattr(item, "p_mkt", getattr(item, "market_prob", getattr(item, "market_prob_at_entry", None)))
            p_model = getattr(item, "p_model", getattr(item, "model_prob", None))
            outcome = getattr(item, "outcome", getattr(item, "y", None))
        if p_mkt is None or p_model is None or outcome is None:
            raise ValueError("resolved item missing p_mkt/p_model/outcome")
        pm = _finite_number(p_mkt, "p_mkt")
        pmod = _finite_number(p_model, "p_model")
        y = _finite_number(outcome, "outcome")
        if not 0.0 <= pm <= 1.0 or not 0.0 <= pmod <= 1.0 or y not in (0.0, 1.0):
            raise ValueError("resolved probabilities/outcome out of range")
        delta = pmod - pm
        numerator += (y - pm) * delta
        denominator += delta * delta
    if denominator <= 0.0:
        return k0
    return min(1.0, max(0.0, numerator / denominator))


def fractional_kelly(p: float, cost: float, lam: float) -> tuple[float, float]:
    prob = _finite_number(p, "p")
    c = _finite_number(cost, "cost")
    lam_v = _finite_number(lam, "lam")
    if not 0.0 <= prob <= 1.0:
        raise ValueError("p must be in [0, 1]")
    if not 0.0 < c < 1.0:
        raise ValueError("cost must be in (0, 1)")
    if lam_v < 0.0:
        raise ValueError("lam must be non-negative")
    denom = 1.0 - c
    full = (prob - c) / denom if denom != 0.0 else 0.0
    return full, lam_v * full
