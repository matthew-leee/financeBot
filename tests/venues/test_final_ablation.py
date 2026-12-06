"""SPEC-W6-03: final four-way causal ablation (V0..V3).

100% offline.  Runs use a short deterministic fixture window and a
small bootstrap so the suite stays fast; economic structure is the
same as the full window.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.ablation as ablation
from src.venues.final_ablation import (
    DEFAULT_SEED,
    FINAL_ABLATION_VERSION,
    V3ComponentGates,
    compute_reproducibility_sha256,
    run_final_ablation,
)

WINDOW = ("2024-01-01", "2024-03-31")
REPORT_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def final_report() -> dict:
    return run_final_ablation(
        window=WINDOW,
        seed=DEFAULT_SEED,
        min_trades=10,
        bootstrap_resamples=100,
        bootstrap_block_days=5,
        now=REPORT_TIME,
    )


def test_final_ablation_four_variants_shared_cost_and_paired_deltas(final_report: dict) -> None:
    assert final_report["spec"] == "SPEC-W6-03"
    assert final_report["final_ablation_version"] == FINAL_ABLATION_VERSION
    assert final_report["seed"] == 42
    assert final_report["min_trades_for_claim"] == 10
    assert final_report["cost_model_shared"] is True
    assert final_report["cost_model_shared_across_variants"] is True
    assert final_report["cost_model_shared_instance"] is True
    assert final_report["window_consistent"] is True
    assert final_report["symbols_consistent"] is True
    assert final_report["evidence_valid"] is True
    assert final_report["symbols"]
    assert final_report["cost_inputs"]["is_zero_cost"] is False
    assert final_report["git_commit"]
    assert final_report["git_dirty"] in (True, False, None)
    required_metrics = (
        "trade_count",
        "net_expectancy_bps",
        "max_drawdown",
        "net_sharpe",
        "carry_pnl",
        "trading_pnl_usd",
        "total_pnl_usd",
        "ai_spend_usd",
        "venue_fees_usd",
        "sufficient_evidence",
        "significance",
        "evidence_valid",
    )
    for variant_id in ("V0", "V1", "V2", "V3"):
        entry = final_report["variants"][variant_id]
        assert entry["status"] == "ok", variant_id
        assert entry["window"] == {
            "start": final_report["data_window"]["start"],
            "end": final_report["data_window"]["end"],
        }
        metrics = entry["metrics"]
        for key in required_metrics:
            assert key in metrics, f"{variant_id} missing {key}"
        assert isinstance(metrics["trade_count"], int)
        assert math.isfinite(float(metrics["venue_fees_usd"]))
        assert float(metrics["venue_fees_usd"]) >= 0.0
        assert metrics["significance"] in (
            "significant",
            "not_significant",
            "insufficient_evidence",
        )
        total = float(metrics["total_pnl_usd"])
        trading = float(metrics["trading_pnl_usd"])
        carry = float(metrics["carry_pnl"])
        assert abs(total - (trading + carry)) < 1e-4, variant_id
    assert set(final_report["paired_comparisons"]) == {
        "V1_vs_V0",
        "V2_vs_V1",
        "V3_vs_V2",
    }
    for label, entry in final_report["paired_comparisons"].items():
        assert entry["paired_delta_bps"] is not None, label
        assert "ci_95_low" in entry
        assert "ci_95_high" in entry
        assert entry["significance"] in (
            "significant",
            "not_significant",
            "insufficient_evidence",
        )
        stats = {"V1_vs_V0": ("V0", "V1"), "V2_vs_V1": ("V1", "V2"), "V3_vs_V2": ("V2", "V3")}
        low_var, high_var = stats[label]
        if final_report["variants"][low_var]["metrics"]["trade_count"] < 10 or final_report["variants"][high_var]["metrics"]["trade_count"] < 10:
            assert entry["significance"] == "insufficient_evidence"
    assert final_report["excluded_components"]
    assert final_report["included_components"]
    assert isinstance(final_report["what_remains_unproven"], list)
    assert final_report["what_remains_unproven"]
    assert final_report["reproducibility_sha256"].strip()


def test_v3_excludes_uncalibrated_components_honestly() -> None:
    gates = V3ComponentGates()
    assert gates.system1_calibrated is False
    assert "system1" in gates.excluded_components()
    assert "polymarket" in gates.excluded_components()
    assert "hyperliquid" in gates.excluded_components()
    assert "intel_v2" in gates.included_components()
    assert "system2" in gates.included_components()
    assert gates.excluded_components() == ("system1", "polymarket", "hyperliquid")
    assert gates.included_components() == ("intel_v2", "system2")
    report = run_final_ablation(
        window=WINDOW,
        seed=DEFAULT_SEED,
        min_trades=10,
        bootstrap_resamples=100,
        bootstrap_block_days=5,
        component_gates=gates,
        now=REPORT_TIME,
    )
    assert report["excluded_components"] == ["system1", "polymarket", "hyperliquid"]
    assert report["included_components"] == ["intel_v2", "system2"]
    assert report["component_gates"]["system1_calibrated"] is False
    v3 = report["variants"]["V3"]
    assert v3["status"] == "ok"
    components = v3["v3_components"]
    assert components["excluded_components"] == ["system1", "polymarket", "hyperliquid"]
    assert components["included_components"] == ["intel_v2", "system2"]
    assert components["system1_multiplier"] == 1.0
    metrics_components = v3["metrics"]["v3_components"]
    assert metrics_components["system1_multiplier"] == 1.0
    assert v3["metrics"]["trade_count"] >= 0
    # With every gate off, V3 must be indistinguishable from V2 economics
    # apart from the explicit zero-effect venue note (still causal).
    report_all_off = run_final_ablation(
        window=WINDOW,
        seed=DEFAULT_SEED,
        min_trades=10,
        bootstrap_resamples=100,
        bootstrap_block_days=5,
        component_gates=V3ComponentGates(
            intel_v2_passed=False,
            system2_passed=False,
            system1_calibrated=False,
            polymarket_passed=False,
            hyperliquid_passed=False,
        ),
        now=REPORT_TIME,
    )
    assert report_all_off["variants"]["V3"]["v3_components"]["system1_multiplier"] == 1.0
    assert set(report_all_off["variants"]["V3"]["v3_components"]["excluded_components"]) == {
        "intel_v2",
        "system2",
        "system1",
        "polymarket",
        "hyperliquid",
    }


def test_final_ablation_min_trades_insufficient_evidence_and_reproducibility_hash() -> None:
    fixture = ablation.build_fixture(window=WINDOW, seed=DEFAULT_SEED)
    low = run_final_ablation(
        window=WINDOW,
        seed=DEFAULT_SEED,
        fixture=fixture,
        min_trades=10,
        bootstrap_resamples=100,
        bootstrap_block_days=5,
        now=REPORT_TIME,
    )
    high = run_final_ablation(
        window=WINDOW,
        seed=DEFAULT_SEED,
        fixture=fixture,
        min_trades=100_000,
        bootstrap_resamples=100,
        bootstrap_block_days=5,
        now=REPORT_TIME,
    )
    assert high["sufficient_evidence"] is False
    assert high["significance"] == "insufficient_evidence"
    for variant_id in ("V0", "V1", "V2", "V3"):
        metrics = high["variants"][variant_id]["metrics"]
        assert metrics["trade_count"] < 100_000
        assert metrics["sufficient_evidence"] is False
        assert metrics["significance"] == "insufficient_evidence"
    for label, entry in high["paired_comparisons"].items():
        assert entry["significance"] == "insufficient_evidence", label
    first_hash = low["reproducibility_sha256"]
    second_hash = compute_reproducibility_sha256(low)
    assert first_hash == second_hash
    repeat = run_final_ablation(
        window=WINDOW,
        seed=DEFAULT_SEED,
        fixture=fixture,
        min_trades=10,
        bootstrap_resamples=100,
        bootstrap_block_days=5,
        now=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    assert repeat["reproducibility_sha256"] == first_hash
    assert repeat["generated_at"] != low["generated_at"]


def test_final_ablation_report_integrates_with_deploy_gate(
    final_report: dict, tmp_path: Path
) -> None:
    from ops.deploy_gate import evaluate_deploy_gate

    path = tmp_path / "report.json"
    path.write_text(json.dumps(final_report), encoding="utf-8")
    for target in ("V2", "V3"):
        allowed, reasons = evaluate_deploy_gate(
            path,
            expected_commit=final_report["git_commit"],
            min_trades=10,
            target_variant=target,
            allow_dirty=True,
        )
        structural = [
            r
            for r in reasons
            if r.startswith("missing_or_false_")
            or "has no metrics object" in r
            or "is unavailable" in r
            or "git_commit is missing" in r
            or "git_dirty_report" in r
        ]
        assert structural == [], (target, reasons)
        assert final_report["cost_model_shared"] is True
        assert final_report["cost_model_shared_instance"] is True
        assert final_report["window_consistent"] is True
        assert final_report["symbols_consistent"] is True
