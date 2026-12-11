"""Compatibility shim after retiring the legacy V1 execution engine.

The dual-horizon engine (``src/strategist.py`` + ``src/tactical_executor.py`` +
``src/portfolio_manager.py`` + ``src/guardrails.py``) is the sole supported
trading engine. Pure helpers ``is_crypto_asset`` and ``decide_action`` are
preserved here for callers that still import them from ``src.execution``.
"""

from __future__ import annotations

import config
from src.primitives import is_crypto_asset, finite_or_none

__all__ = ["is_crypto_asset", "decide_action", "run"]


def decide_action(prob_up: float) -> str:
    """Pure legacy threshold classifier helper (kept for compatibility)."""
    p = finite_or_none(prob_up)
    if p is None:
        return "HOLD"
    if p >= float(config.BUY_THRESHOLD):
        return "BUY"
    if p <= float(config.SELL_THRESHOLD):
        return "SELL"
    return "HOLD"


def run() -> None:
    """Legacy engine is retired; direct callers to the dual-horizon engine."""
    raise RuntimeError(
        "The legacy single-model execution engine has been retired in favor of "
        "the dual-horizon engine. Run `python run_bot.py --engine dual`."
    )
