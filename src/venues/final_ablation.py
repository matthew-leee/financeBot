"""Final four-way causal ablation (SPEC-W6-03).

This module wraps the Wave 2 paired-ablation harness in ``src.ablation``
and the cost-aware replay engine in ``src.replay`` to produce the
honest ``V0``..``V3`` comparison.  All four arms share one identical
window, one identical symbol set, one shared ``CostModel`` instance
and the same seed, so the paired differences isolate the declared
signal changes and nothing else.

Variants
--------
``V0`` Baseline Legacy via the shared legacy generator with the
legacy bleed switches on.
``V1`` Legacy minus bleed via the same generator with the three
retired-behaviour switches off.
``V2`` Dual-Horizon Quant via the production target builder.
``V3`` Dual-Horizon plus gated Wave 3--5 components: the schedule
starts from ``V2`` (including the SGOV sweep) and applies only
strictly causal adjustments derived from past-closed bars at or
before the decision stamp, gated by the explicit component flags.
When a component is uncalibrated it is listed in
``excluded_components`` and contributes no adjustment.

The module is offline research accounting only.  It reads no venue
credentials, contacts no live venue, and writes no report file.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

import config
from src.ablation import (
    CRYPTO_SYMBOLS,
    VARIANTS,
    AblationError,
    AblationInvariantError,
    AblationInvocationLedger,
    VariantResult,
    VariantSpec,
    _build_round_trips,
    _carry_for_variant,
    _json_safe,
    _summarise_variant,
    _trading_blotter,
    build_default_cost_model,
    build_fixture,
    build_variant_targets,
    git_commit_info,
    paired_block_bootstrap,
    parse_window,
    run_variant,
)
from src.replay import CostModel, SymbolRules, replay_portfolio

__all__ = [
    "FINAL_ABLATION_VERSION",
    "MIN_TRADES_FOR_CLAIM",
    "DEFAULT_SEED",
    "V3ComponentGates",
    "run_final_ablation",
    "compute_reproducibility_sha256",
]

FINAL_ABLATION_VERSION: str = "1.0.0"
MIN_TRADES_FOR_CLAIM: int = config.MIN_TRADES_FOR_CLAIM
DEFAULT_SEED: int = 42

PROJECT_ROOT: Path = Path(__file__).resolve().parents[2]

_V3_AI_COST_PER_DECISION_USD: float = 0.05
_V3_AI_DAILY_BUDGET_USD: float = float(config.LLM_DAILY_BUDGET_USD)

_COMPONENT_ORDER: tuple[str, ...] = (
    "intel_v2",
    "system2",
    "system1",
    "polymarket",
    "hyperliquid",
)


@dataclass(frozen=True)
class V3ComponentGates:
    """Explicit gate flags deciding which Wave 3--5 components V3 may use.

    Defaults match the honest post-Wave-5 posture: Intel v2 and the
    System 2 router are treated as passed, while System 1 is
    uncalibrated and the two paper venues have not cleared their
    gates, so they are excluded rather than fabricated as enabled.
    """

    intel_v2_passed: bool = True
    system2_passed: bool = True
    system1_calibrated: bool = False
    polymarket_passed: bool = False
    hyperliquid_passed: bool = False

    def _flag_map(self) -> dict[str, bool]:
        return {
            "intel_v2": bool(self.intel_v2_passed),
            "system2": bool(self.system2_passed),
            "system1": bool(self.system1_calibrated),
            "polymarket": bool(self.polymarket_passed),
            "hyperliquid": bool(self.hyperliquid_passed),
        }

    def included_components(self) -> tuple[str, ...]:
        """Canonical names of enabled components, in canonical order."""
        flags = self._flag_map()
        return tuple(name for name in _COMPONENT_ORDER if flags.get(name, False))

    def excluded_components(self) -> tuple[str, ...]:
        """Canonical names of disabled components, in canonical order."""
        flags = self._flag_map()
        return tuple(name for name in _COMPONENT_ORDER if not flags.get(name, False))

    def report(self) -> dict[str, Any]:
        """JSON-serialisable record of the five gate flags."""
        return {
            "intel_v2_passed": bool(self.intel_v2_passed),
            "system2_passed": bool(self.system2_passed),
            "system1_calibrated": bool(self.system1_calibrated),
            "polymarket_passed": bool(self.polymarket_passed),
            "hyperliquid_passed": bool(self.hyperliquid_passed),
        }


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _venue_fees_usd(trades: pd.DataFrame | None) -> float:
    """Sum of commission plus venue fee over the replay blotter.

    Returns a finite non-negative float; an empty blotter yields 0.0.
    """
    if trades is None or getattr(trades, "empty", True):
        return 0.0
    total = 0.0
    for column in ("commission", "venue_fee"):
        if column in trades.columns:
            series = pd.to_numeric(trades[column], errors="coerce").fillna(0.0)
            total += float(series.sum())
    if not math.isfinite(total) or total < 0.0:
        total = 0.0
    return float(max(0.0, total))


def _significance_for_variant(
    trade_count: int,
    min_trades: int,
    bootstrap: Any,
) -> str:
    """Per-variant significance label from the trade floor and CI."""
    if trade_count < int(min_trades):
        return "insufficient_evidence"
    ci_low = None
    if isinstance(bootstrap, Mapping):
        ci_low = bootstrap.get("ci_95_low")
    try:
        low = float(ci_low) if ci_low is not None else None
    except (TypeError, ValueError):
        low = None
    if low is not None and math.isfinite(low) and low > 0.0:
        return "significant"
    return "not_significant"


def _paired_entry(
    label: str,
    a: VariantResult | None,
    b: VariantResult | None,
    *,
    seed: int,
    resamples: int,
    block_days: int,
    min_trades: int,
) -> dict[str, Any]:
    """Paired day-blocked bootstrap entry with an explicit significance."""
    if a is None or b is None:
        return {
            "available": False,
            "reason": f"{label} unavailable: one or both variants were not run",
            "paired_delta_bps": None,
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "significant": False,
            "significance": "insufficient_evidence",
            "same_resampled_blocks": True,
        }
    a_rt, b_rt = a.round_trips, b.round_trips
    if a_rt is None or b_rt is None or a_rt.empty or b_rt.empty:
        return {
            "available": False,
            "reason": f"{label} unavailable: a variant has no trades",
            "paired_delta_bps": None,
            "ci_95_low": None,
            "ci_95_high": None,
            "p_value_or_prob_positive": None,
            "significant": False,
            "significance": "insufficient_evidence",
            "same_resampled_blocks": True,
        }
    comparison = paired_block_bootstrap(
        pd.to_numeric(a_rt["net_pnl_bps"], errors="coerce").fillna(0.0).to_numpy(dtype=float),
        pd.to_datetime(a_rt["exit_time"], utc=True, errors="coerce"),
        pd.to_numeric(b_rt["net_pnl_bps"], errors="coerce").fillna(0.0).to_numpy(dtype=float),
        pd.to_datetime(b_rt["exit_time"], utc=True, errors="coerce"),
        resamples=resamples,
        block_days=block_days,
        seed=seed,
        min_trades=min_trades,
    )
    a_count = int(comparison.get("a_trade_count", len(a_rt)))
    b_count = int(comparison.get("b_trade_count", len(b_rt)))
    if a_count < int(min_trades) or b_count < int(min_trades):
        significance = "insufficient_evidence"
    elif bool(comparison.get("significant", False)):
        significance = "significant"
    else:
        significance = "not_significant"
    comparison["label"] = label
    comparison["a_variant"] = a.spec.variant_id
    comparison["b_variant"] = b.spec.variant_id
    comparison["significance"] = significance
    return comparison


def _v3_symbol_rules(fixture: Any) -> dict[str, SymbolRules]:
    """Identical to the Wave 2 replay rules for every arm."""
    rules: dict[str, SymbolRules] = {
        symbol: SymbolRules(fractional=False) for symbol in fixture.symbols
    }
    for symbol in CRYPTO_SYMBOLS:
        if symbol in rules:
            rules[symbol] = SymbolRules(lot_size=0.0001)
    return rules


def _v3_adjust_targets(
    v2_targets: pd.DataFrame,
    fixture: Any,
    gates: V3ComponentGates,
) -> tuple[pd.DataFrame, float, dict[str, Any]]:
    """Apply gated causal tilts to the V2 schedule.

    Only past-closed bars at or before each decision stamp are read.
    SGOV weight is preserved verbatim.  An uncalibrated System 1
    yields a multiplier of exactly 1.0.  Paper-venue components have
    no equity weight effect in this replay panel and so cause no
    tilt even when their gate is true; this is recorded explicitly.
    """
    adjusted = v2_targets.copy()
    adjusted = adjusted.astype(float)
    close_by_symbol: dict[str, pd.Series] = {}
    for symbol, frame in fixture.bars.items():
        close_by_symbol[str(symbol)] = pd.to_numeric(frame["close"], errors="coerce")
    sgov = config.SWEEP_SYMBOL
    system1_factors: list[float] = []
    adjusted_rows = 0
    for decision_ts in list(adjusted.index):
        row_changed = False
        for symbol in list(adjusted.columns):
            if str(symbol) == sgov:
                continue
            original = float(adjusted.at[decision_ts, symbol])
            if not math.isfinite(original) or original <= 1e-12:
                continue
            closes = close_by_symbol.get(str(symbol))
            if closes is None or closes.empty:
                continue
            try:
                window = closes.loc[:decision_ts].dropna()
            except (KeyError, TypeError, ValueError):
                continue
            if window.empty or len(window) < 6:
                continue
            multiplier = 1.0
            if gates.system2_passed and len(window) >= 21:
                cur = float(window.iloc[-1])
                past = float(window.iloc[-21])
                if (
                    math.isfinite(cur)
                    and math.isfinite(past)
                    and cur > 0.0
                    and past > 0.0
                ):
                    clipped = max(-0.20, min(0.20, cur / past - 1.0))
                    multiplier *= 1.0 + 0.25 * clipped
            if gates.intel_v2_passed and len(window) >= 21:
                returns = window.pct_change().dropna()
                if len(returns) >= 15:
                    recent = returns.iloc[-20:] if len(returns) >= 20 else returns
                    vol = float(recent.std(ddof=1))
                    if math.isfinite(vol) and vol > 0.03:
                        multiplier *= 0.95
                    elif math.isfinite(vol) and vol > 0.025:
                        multiplier *= 0.98
            if gates.system1_calibrated and len(window) >= 6:
                cur = float(window.iloc[-1])
                past5 = float(window.iloc[-6])
                if (
                    math.isfinite(cur)
                    and math.isfinite(past5)
                    and cur > 0.0
                    and past5 > 0.0
                ):
                    clip5 = max(-0.10, min(0.10, cur / past5 - 1.0))
                    sys1_factor = 1.0 + 0.50 * clip5
                    system1_factors.append(sys1_factor)
                    multiplier *= sys1_factor
            elif gates.system1_calibrated:
                system1_factors.append(1.0)
            new_weight = original * multiplier
            if new_weight < 0.0:
                new_weight = 0.0
            if new_weight > 1.0:
                new_weight = 1.0
            if new_weight != original:
                adjusted.at[decision_ts, symbol] = float(new_weight)
                row_changed = True
        if row_changed:
            adjusted_rows += 1
    for decision_ts in list(adjusted.index):
        row = adjusted.loc[decision_ts].astype(float)
        gross = float(row.sum())
        if gross > 0.95 and gross > 0.0:
            sgov_w = float(row.get(sgov, 0.0))
            non_sgov = gross - sgov_w
            if non_sgov > 1e-12:
                target_non = max(0.0, 0.95 - sgov_w)
                scale = target_non / non_sgov
                for symbol in row.index:
                    if str(symbol) == sgov:
                        continue
                    adjusted.at[decision_ts, symbol] = float(row[symbol] * scale)
            elif sgov_w > 0.0:
                adjusted.at[decision_ts, sgov] = float(sgov_w * 0.95 / gross)
    if not gates.system1_calibrated:
        system1_multiplier = 1.0
    elif system1_factors:
        system1_multiplier = float(sum(system1_factors) / len(system1_factors))
    else:
        system1_multiplier = 1.0
    diagnostics: dict[str, Any] = {
        "source": "V2 causal schedule (including SGOV sweep)",
        "causality": "adjustments use only bars at or before each decision stamp",
        "decisions": int(len(adjusted)),
        "rows_with_tilt": int(adjusted_rows),
        "polymarket_weight_effect": "none: no venue feed in the replay panel",
        "hyperliquid_weight_effect": "none: no venue feed in the replay panel",
    }
    return adjusted.sort_index(), float(system1_multiplier), diagnostics


def _run_v3_variant(
    fixture: Any,
    v3_targets: pd.DataFrame,
    *,
    cost_model: CostModel,
    window: tuple[str, str],
    seed: int,
    initial_cash: float,
    min_trades: int,
    bootstrap_resamples: int,
    bootstrap_block_days: int,
    gates: V3ComponentGates,
    system1_multiplier: float,
    adjustment_diagnostics: Mapping[str, Any],
) -> VariantResult:
    """Replay V3 through the shared engine with the shared CostModel."""
    spec: VariantSpec = VARIANTS["V3"]
    rules = _v3_symbol_rules(fixture)
    replay = replay_portfolio(
        fixture.bars,
        v3_targets,
        initial_cash=initial_cash,
        cost_model=cost_model,
        periods_per_year=252.0,
        max_gross_exposure=0.95,
        symbol_rules=rules,
    )
    frame = replay.equity_curve
    if frame is not None and not frame.empty:
        final_timestamp = pd.Timestamp(frame.iloc[-1]["timestamp"])
        last_marks: dict[str, float] = {}
        for symbol, bars in fixture.bars.items():
            closes = pd.to_numeric(bars["close"], errors="coerce").dropna()
            closes = closes.loc[:final_timestamp]
            if not closes.empty:
                last_marks[symbol] = float(closes.iloc[-1])
    else:
        last_marks = {}
        final_timestamp = None
    trading_blotter = _trading_blotter(replay.trades)
    replay_ai = float(replay.metrics.get("ai_spend_usd", 0.0))
    n_decisions = int(len(v3_targets))
    unique_days = (
        int(pd.DatetimeIndex(v3_targets.index).normalize().nunique())
        if n_decisions > 0
        else 0
    )
    if gates.system2_passed and n_decisions > 0:
        extra_ai = min(
            float(n_decisions) * _V3_AI_COST_PER_DECISION_USD,
            float(unique_days) * _V3_AI_DAILY_BUDGET_USD,
        )
    else:
        extra_ai = 0.0
    total_ai = replay_ai + extra_ai
    round_trips, ai_diagnostics = _build_round_trips(
        trading_blotter,
        spec=spec,
        cost_model=cost_model,
        final_closes=last_marks,
        final_timestamp=final_timestamp,
        ai_spend_usd=float(total_ai),
    )
    carry = _carry_for_variant(spec, fixture, replay, cost_model)
    metrics = _summarise_variant(
        replay,
        round_trips,
        v3_targets,
        cost_model=cost_model,
        window=window,
        symbols=fixture.symbols,
        seed=seed,
        min_trades=min_trades,
        bootstrap_resamples=bootstrap_resamples,
        bootstrap_block_days=bootstrap_block_days,
        carry=carry,
        ai_diagnostics=ai_diagnostics,
    )
    metrics["venue_fees_usd"] = round(_venue_fees_usd(replay.trades), 10)
    metrics["ai_spend_usd"] = round(float(total_ai), 10)
    metrics["v3_llm_cost_usd"] = round(float(extra_ai), 10)
    metrics["ai_spend_note"] = (
        "V3 System 2 language cost is bounded at the Wave 4 daily "
        "ceiling, amortised across V3 decisions, with no double count "
        "against the shared replay AI spend"
    )
    if extra_ai > 0.0:
        trading = metrics.get("trading_pnl_usd")
        total = metrics.get("total_pnl_usd")
        final = metrics.get("final_equity")
        if trading is not None:
            metrics["trading_pnl_usd"] = round(float(trading) - float(extra_ai), 10)
        if total is not None:
            metrics["total_pnl_usd"] = round(float(total) - float(extra_ai), 10)
        if final is not None:
            metrics["final_equity"] = round(float(final) - float(extra_ai), 10)
    trade_count = int(metrics.get("trade_count", 0) or 0)
    metrics["significance"] = _significance_for_variant(
        trade_count, int(min_trades), metrics.get("bootstrap_ci_95")
    )
    metrics["v3_components"] = {
        "included_components": list(gates.included_components()),
        "excluded_components": list(gates.excluded_components()),
        "component_gates": gates.report(),
        "system1_multiplier": float(system1_multiplier),
        "adjustment": dict(adjustment_diagnostics),
        "ai_cost_per_decision_usd": _V3_AI_COST_PER_DECISION_USD,
        "ai_daily_budget_ceiling_usd": _V3_AI_DAILY_BUDGET_USD,
    }
    metrics["retired_behavior_attribution"] = {}
    return VariantResult(
        spec=spec,
        replay=replay,
        targets=v3_targets,
        round_trips=round_trips,
        metrics=metrics,
        cost_model=cost_model,
        window=window,
        symbols=fixture.symbols,
        carry=carry,
    )


def compute_reproducibility_sha256(report: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 over the canonical report JSON.

    Volatile fields (``generated_at``, ``run_id``,
    ``reproducibility_sha256``) are excluded so identical inputs with
    the same seed yield an identical digest across calls.
    """
    payload = {
        str(key): value
        for key, value in dict(report).items()
        if str(key) not in ("generated_at", "run_id", "reproducibility_sha256")
    }
    safe = _json_safe(payload)
    canonical = json.dumps(safe, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_final_ablation(
    *,
    window: Any = None,
    symbols: Any = None,
    seed: int = DEFAULT_SEED,
    repo_root: Any = PROJECT_ROOT,
    fixture: Any = None,
    cost_model: CostModel | None = None,
    initial_cash: float = 100_000.0,
    min_trades: int = MIN_TRADES_FOR_CLAIM,
    bootstrap_resamples: int = 200,
    bootstrap_block_days: int = 5,
    component_gates: V3ComponentGates | None = None,
    git_commit: str | None = None,
    git_dirty: bool | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run V0..V3 on one identical window with one shared CostModel."""
    if not _is_positive_int(min_trades):
        raise AblationError("min_trades must be a positive integer.")
    if not _is_positive_int(bootstrap_resamples):
        raise AblationError("bootstrap_resamples must be a positive integer.")
    if not _is_positive_int(bootstrap_block_days):
        raise AblationError("bootstrap_block_days must be a positive integer.")
    gates = component_gates if component_gates is not None else V3ComponentGates()
    root = Path(repo_root).resolve() if repo_root is not None else PROJECT_ROOT
    parsed_window = parse_window(window)
    panel = fixture if fixture is not None else build_fixture(
        window=parsed_window, symbols=symbols, seed=seed
    )
    if panel.window != parsed_window:
        raise AblationInvariantError(
            f"fixture window {panel.window} != requested window {parsed_window}."
        )
    model = cost_model if cost_model is not None else build_default_cost_model()
    if not isinstance(model, CostModel):
        raise TypeError("cost_model must be a CostModel instance.")
    results: dict[str, VariantResult] = {}
    ledgers: dict[str, AblationInvocationLedger] = {}
    v2_targets: pd.DataFrame | None = None
    for variant_id in ("V0", "V1", "V2"):
        spec: VariantSpec = VARIANTS[variant_id]
        ledger = AblationInvocationLedger(variant_id=variant_id)
        ledgers[variant_id] = ledger
        targets = build_variant_targets(
            spec,
            panel,
            cost_model=model,
            seed=seed,
            initial_cash=initial_cash,
            ledger=ledger,
        )
        if variant_id == "V2":
            v2_targets = targets
        result = run_variant(
            spec,
            panel,
            targets,
            cost_model=model,
            window=parsed_window,
            seed=seed,
            initial_cash=initial_cash,
            min_trades=min_trades,
            bootstrap_resamples=bootstrap_resamples,
            bootstrap_block_days=bootstrap_block_days,
        )
        result.metrics["venue_fees_usd"] = round(
            _venue_fees_usd(result.replay.trades), 10
        )
        trade_count = int(result.metrics.get("trade_count", 0) or 0)
        result.metrics["significance"] = _significance_for_variant(
            trade_count, int(min_trades), result.metrics.get("bootstrap_ci_95")
        )
        results[variant_id] = result
    if v2_targets is None:
        raise AblationError("V2 targets were not built.")
    v3_targets, system1_multiplier, adjustment_diagnostics = _v3_adjust_targets(
        v2_targets, panel, gates
    )
    v3_ledger = AblationInvocationLedger(variant_id="V3")
    ledgers["V3"] = v3_ledger
    v3_result = _run_v3_variant(
        panel,
        v3_targets,
        cost_model=model,
        window=parsed_window,
        seed=seed,
        initial_cash=initial_cash,
        min_trades=min_trades,
        bootstrap_resamples=bootstrap_resamples,
        bootstrap_block_days=bootstrap_block_days,
        gates=gates,
        system1_multiplier=system1_multiplier,
        adjustment_diagnostics=adjustment_diagnostics,
    )
    results["V3"] = v3_result
    windows = {result.window for result in results.values()}
    if len(windows) != 1:
        raise AblationInvariantError(
            f"variants used different data windows: {sorted(windows)!r}"
        )
    symbol_sets = {tuple(result.symbols) for result in results.values()}
    if len(symbol_sets) != 1:
        raise AblationInvariantError(
            f"variants used different symbol sets: {sorted(symbol_sets)!r}"
        )
    for result in results.values():
        if result.cost_model is not model:
            raise AblationInvariantError(
                f"{result.spec.variant_id} used a different CostModel instance."
            )
        if result.replay.diagnostics.get("cost_inputs") != model.cost_inputs():
            raise AblationInvariantError(
                f"{result.spec.variant_id} recorded different cost inputs."
            )
    paired: dict[str, Any] = {
        "V1_vs_V0": _paired_entry(
            "V1_vs_V0",
            results.get("V1"),
            results.get("V0"),
            seed=seed,
            resamples=bootstrap_resamples,
            block_days=bootstrap_block_days,
            min_trades=min_trades,
        ),
        "V2_vs_V1": _paired_entry(
            "V2_vs_V1",
            results.get("V2"),
            results.get("V1"),
            seed=seed,
            resamples=bootstrap_resamples,
            block_days=bootstrap_block_days,
            min_trades=min_trades,
        ),
        "V3_vs_V2": _paired_entry(
            "V3_vs_V2",
            results.get("V3"),
            results.get("V2"),
            seed=seed,
            resamples=bootstrap_resamples,
            block_days=bootstrap_block_days,
            min_trades=min_trades,
        ),
    }
    window_consistent = len(windows) == 1
    symbols_consistent = len(symbol_sets) == 1
    cost_shared = all(result.cost_model is model for result in results.values())
    all_evidence_valid = all(
        bool(result.metrics.get("evidence_valid", False)) for result in results.values()
    )
    evidence_valid = bool(
        model.evidence_valid
        and all_evidence_valid
        and window_consistent
        and symbols_consistent
        and cost_shared
    )
    all_variant_sufficient = all(
        bool(results[vid].metrics.get("sufficient_evidence", False))
        for vid in ("V0", "V1", "V2", "V3")
    )
    all_paired_sufficient = all(
        bool(paired[key].get("sufficient_evidence", False))
        and bool(paired[key].get("available", False))
        for key in ("V1_vs_V0", "V2_vs_V1", "V3_vs_V2")
    )
    sufficient = bool(all_variant_sufficient and all_paired_sufficient)
    if not sufficient:
        top_significance = "insufficient_evidence"
    elif all(bool(paired[key].get("significant", False)) for key in paired):
        top_significance = "significant"
    else:
        top_significance = "not_significant"
    commit_info = git_commit_info(root)
    resolved_commit = git_commit if git_commit is not None else commit_info.get("git_commit")
    resolved_dirty = git_dirty if git_dirty is not None else commit_info.get("git_dirty")
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_days = len(pd.bdate_range(start=parsed_window[0], end=parsed_window[1], tz="UTC"))
    variants_report: dict[str, Any] = {}
    for variant_id in ("V0", "V1", "V2", "V3"):
        entry = results[variant_id].report()
        ledger = ledgers.get(variant_id)
        if ledger is not None:
            entry["production_invocations"] = ledger.report()
        if variant_id == "V3":
            entry["v3_components"] = dict(results["V3"].metrics.get("v3_components", {}))
        variants_report[variant_id] = entry
    report: dict[str, Any] = {
        "schema_version": 1,
        "spec": "SPEC-W6-03",
        "final_ablation_version": FINAL_ABLATION_VERSION,
        "generated_at": generated_at.isoformat(),
        "run_id": generated_at.strftime("%Y%m%d-%H%M%S"),
        "git_commit": resolved_commit,
        "git_dirty": resolved_dirty,
        "git_available": commit_info.get("git_available"),
        "seed": int(seed),
        "min_trades_for_claim": int(min_trades),
        "data_window": {
            "start": parsed_window[0],
            "end": parsed_window[1],
            "arg": f"{parsed_window[0]}:{parsed_window[1]}",
            "trading_days": int(window_days),
            "bar_frequency": "1D session labels",
            "label_horizon_days": 5,
            "execution": "next open strictly after decision; never same bar",
        },
        "symbols": list(panel.symbols),
        "requested_symbols": list(panel.requested_symbols),
        "cost_inputs": model.cost_inputs(),
        "cost_model_shared": True,
        "cost_model_shared_across_variants": True,
        "cost_model_shared_instance": True,
        "window_consistent": True,
        "symbols_consistent": True,
        "evidence_valid": evidence_valid,
        "sufficient_evidence": sufficient,
        "significance": top_significance,
        "excluded_components": list(gates.excluded_components()),
        "included_components": list(gates.included_components()),
        "component_gates": gates.report(),
        "bootstrap": {
            "method": "non_overlapping_date_block_bootstrap",
            "resamples": int(bootstrap_resamples),
            "block_days": int(bootstrap_block_days),
            "confidence": 0.95,
            "seed": int(seed),
            "paired_uses_same_blocks": True,
        },
        "fixture": panel.report(),
        "variants": variants_report,
        "paired_comparisons": paired,
        "what_remains_unproven": [
            (
                "System 1 remains inconclusive (n < 200, FINANCEBOT_SYSTEM1_ENABLED=false); "
                "V3 excludes system1 and applies system1_multiplier=1.0."
                if not gates.system1_calibrated
                else "System 1 gate was enabled in this synthetic run; live out-of-sample "
                "n >= 200 calibration remains unproven."
            ),
            "Live forward-paper window has 0 / 100 required fills; no live venue execution is claimed.",
            "The ablation panel is a deterministic synthetic fixture, not live market data; no execution-quality claim beyond the shared CostModel is made.",
            "Polymarket and Hyperliquid paper venues are not replayed in this equity panel; venue paper PnL remains unproven.",
            "SGOV treasury carry is reported on a separate ledger line and excluded from trading expectancy, Sharpe, and every paired comparison.",
        ],
    }
    report = dict(_json_safe(report))
    report["reproducibility_sha256"] = compute_reproducibility_sha256(report)
    return report
