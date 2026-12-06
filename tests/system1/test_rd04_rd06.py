"""SPEC-W5-04 offline tests: capped RD-04 / RD-06 evaluation.

100% offline: every captured call is an injected mock.  The committed snapshot
test fails loudly until the orchestrator runs the single capped live capture;
it never skips.
"""

from __future__ import annotations

import json
import socket
import subprocess
import urllib.request
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from src.edge import DEFAULT_SYMBOL_COST_MODEL
from src.system1.client import SYSTEMONE_DEFAULT_MODEL, SYSTEMONE_ENDPOINT
from src.system1.eval_rd04_rd06 import (
    EVAL_SCHEMA_VERSION,
    INCONCLUSIVE_VERDICT_DETAIL,
    MAX_W5_EVAL_BUDGET_USD,
    MIN_LIVE_OOS_CALIBRATION_SAMPLES,
    RD04_EXPECTED_RESOLVED_MODEL,
    RD04_PROVIDER,
    RUBRIC_IDS,
    assert_no_secrets_in_text,
    build_eval_scenarios,
    corpus_digest,
    evaluate_rd04,
    evaluate_rd06,
    evaluate_snapshot,
    render_rd04_markdown,
    render_rd06_markdown,
)
from src.system1.rubrics import RUBRICS

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RD01 = PROJECT_ROOT / "tests" / "intel" / "fixtures" / "rd01_sample_corpus.json"
RD08 = PROJECT_ROOT / "tests" / "intel" / "fixtures" / "rd08_adversarial_corpus.json"
SNAPSHOT_FIXTURE = Path(__file__).parent / "fixtures" / "w5_system1_snapshot.json"
RD04_ARTIFACT = PROJECT_ROOT / "artifacts" / "research" / "RD-04-system1-edge.md"
RD06_ARTIFACT = PROJECT_ROOT / "artifacts" / "research" / "RD-06-system1-models.md"

WAVE2_BPS = DEFAULT_SYMBOL_COST_MODEL.all_in_round_trip_bps(
    spread_bps=1.0231, atr_bps=91.473, symbol="TEST"
)


def _cost_bps(cost_usd: str, notional_usd: str = "1000.00") -> float:
    return float((Decimal(cost_usd) / Decimal(notional_usd)) * Decimal("10000"))


def _scenario(
    index: int,
    day: str,
    *,
    realized: float = -100.0,
    early: float = -20.0,
    label: str = "reject",
    symbol: str = "AAPL",
    catalyst_gold: str | None = None,
    macro_gold: str | None = None,
    thesis_gold: str | None = None,
) -> dict:
    event_id = f"test-evt-{index:03d}"
    scenario_id = f"test-scenario-{index:03d}"
    catalyst = catalyst_gold or ("authentic" if label == "pass" else "not_authentic")
    macro = macro_gold or ("aligned" if label == "pass" else "misaligned")
    thesis = thesis_gold or ("intact" if label == "pass" else "broken")
    return {
        "scenario_id": scenario_id,
        "human_label": label,
        "source": "fixture",
        "trading_day": day,
        "notional_usd": "1000.00",
        "wave2_round_trip_cost_bps": WAVE2_BPS,
        "wave2_cost_inputs": {"symbol": symbol, "spread_bps": 1.0231, "atr20_bps": 91.473},
        "realized_gross_return_bps": realized,
        "early_exit_gross_return_bps": early,
        "catalyst_state": {
            "event_id": event_id,
            "source_url": f"https://example.test/events/{index:03d}",
            "event_time": f"{day}T12:00:00+00:00",
            "available_at": f"{day}T12:30:00+00:00",
            "symbol": symbol,
            "title": f"Synthetic scenario {index:03d}",
            "summary": f"Synthetic fixture summary for scenario {index:03d}.",
            "source": "fixture",
        },
        "macro_state": {
            "symbol": symbol,
            "regime": "risk_aware",
            "proposed_direction": "long",
            "horizon_days": 3,
            "target_weight": 0.05,
        },
        "thesis_state": {
            "symbol": symbol,
            "event_id": event_id,
            "original_thesis": f"Synthetic thesis {index:03d}",
            "new_material_event": f"Synthetic update {index:03d}",
            "position": "long",
            "holding_days": 3,
        },
        "gold_labels": {
            "catalyst_authenticity": catalyst,
            "macro_regime_alignment": macro,
            "thesis_integrity": thesis,
        },
    }


def _probs(rubric_id: str, choice: str) -> dict[str, float]:
    choices = tuple(RUBRICS[rubric_id]["choices"])
    if choice == "abstain":
        return {label: (1.0 if label == "abstain" else 0.0) for label in choices}
    return {label: (0.9 if label == choice else 0.05) for label in choices}


def _call(
    scenario_id: str,
    rubric_id: str,
    choice: str,
    *,
    cost_usd: str = "0.000006",
    latency_ms: int = 10,
    schema_valid: bool = True,
    probabilities: dict[str, float] | None = None,
) -> dict:
    return {
        "scenario_id": scenario_id,
        "rubric_id": rubric_id,
        "schema_valid": schema_valid,
        "error": None,
        "request_key": None,
        "model_requested": SYSTEMONE_DEFAULT_MODEL,
        "model_resolved": RD04_EXPECTED_RESOLVED_MODEL,
        "provider": RD04_PROVIDER,
        "choice": choice if schema_valid else None,
        "choice_probabilities": (
            dict(probabilities)
            if probabilities is not None
            else _probs(rubric_id, choice)
        )
        if schema_valid
        else {},
        "confidence": 0.9 if schema_valid else None,
        "latency_ms": latency_ms,
        "usage": (
            {
                "input_tokens": 300,
                "output_tokens": 1,
                "provider_cost_usd": "0.000006",
            }
            if schema_valid
            else None
        ),
        "cost_usd": cost_usd if schema_valid else "0",
    }


def _snapshot(
    scenarios: list[dict],
    calls: list[dict],
    *,
    live_n: int = 0,
    synthetic: bool = True,
    cap: str = "0.08",
    captured_at: str = "2026-12-06T00:00:00+00:00",
) -> dict:
    total = sum((Decimal(str(call.get("cost_usd", "0"))) for call in calls), Decimal("0"))
    return {
        "schema_version": EVAL_SCHEMA_VERSION,
        "captured_at": captured_at,
        "budget_cap_usd": cap,
        "corpus_digest": corpus_digest(scenarios),
        "scenarios": scenarios,
        "calls": calls,
        "live_out_of_sample_n": live_n,
        "is_live_api_synthetic_corpus_capture": synthetic,
        "total_cost_usd": format(total, "f"),
    }


def _perfect_calls(scenarios: list[dict], *, cost_usd: str = "0.000006") -> list[dict]:
    calls: list[dict] = []
    for scenario in scenarios:
        for rubric_id in RUBRIC_IDS:
            calls.append(
                _call(
                    scenario["scenario_id"],
                    rubric_id,
                    scenario["gold_labels"][rubric_id],
                    cost_usd=cost_usd,
                )
            )
    return calls


# ---------------------------------------------------------------------------
# 1. Paired delta math and day-blocked bootstrap CI on known answers
# ---------------------------------------------------------------------------


def test_rd04_paired_delta_and_bootstrap_ci_on_known_deltas() -> None:
    days = [f"2026-12-0{index}" for index in range(1, 6)]
    scenarios: list[dict] = []
    calls: list[dict] = []
    for index, day in enumerate(days):
        # Authentic catalyst but the thesis breaks: D3 should exit early at a
        # smaller loss than D0/D1/D2 hold to horizon.
        broken = _scenario(
            2 * index,
            day,
            realized=-100.0,
            early=-20.0,
            label="pass",
            catalyst_gold="authentic",
            macro_gold="aligned",
            thesis_gold="broken",
        )
        # Inauthentic catalyst: D1 and later should veto the entry.
        rejected = _scenario(
            2 * index + 1,
            day,
            realized=-100.0,
            early=-20.0,
            label="reject",
            catalyst_gold="not_authentic",
            macro_gold="misaligned",
            thesis_gold="broken",
        )
        scenarios.extend([broken, rejected])
        calls.extend(
            [
                _call(broken["scenario_id"], "catalyst_authenticity", "authentic"),
                _call(broken["scenario_id"], "macro_regime_alignment", "aligned"),
                _call(broken["scenario_id"], "thesis_integrity", "broken"),
                _call(rejected["scenario_id"], "catalyst_authenticity", "not_authentic"),
                _call(rejected["scenario_id"], "macro_regime_alignment", "misaligned"),
                _call(rejected["scenario_id"], "thesis_integrity", "broken"),
            ]
        )
    snapshot = _snapshot(scenarios, calls)

    evaluation = evaluate_rd04(snapshot)
    assert evaluation["n_scenarios"] == 10
    assert evaluation["n_days"] == 5
    arms = evaluation["arms"]
    cost = _cost_bps("0.000006")

    d0_net = -100.0 - WAVE2_BPS
    d1_mean = ((-100.0 - WAVE2_BPS - cost) + (-cost)) / 2.0
    d2_mean = ((-100.0 - WAVE2_BPS - 2.0 * cost) + (-2.0 * cost)) / 2.0
    d3_mean = ((-20.0 - WAVE2_BPS - 3.0 * cost) + (-2.0 * cost)) / 2.0

    assert arms["D0"]["net_expectancy_bps"] == pytest.approx(round(d0_net, 6))
    assert arms["D0"]["call_count"] == 0
    assert arms["D0"]["total_system1_cost_usd"] == "0"
    assert arms["D1"]["net_expectancy_bps"] == pytest.approx(round(d1_mean, 6))
    assert arms["D1"]["incremental_net_edge_bps"] == pytest.approx(round(d1_mean - d0_net, 6))
    assert arms["D2"]["net_expectancy_bps"] == pytest.approx(round(d2_mean, 6))
    assert arms["D2"]["incremental_net_edge_bps"] == pytest.approx(round(d2_mean - d0_net, 6))
    assert arms["D3"]["net_expectancy_bps"] == pytest.approx(round(d3_mean, 6))
    assert arms["D3"]["incremental_net_edge_bps"] == pytest.approx(round(d3_mean - d0_net, 6))

    assert arms["D1"]["n_trades"] == 5
    assert arms["D1"]["veto_count"] == 5
    assert arms["D2"]["n_trades"] == 5
    assert arms["D2"]["veto_count"] == 5
    assert arms["D3"]["n_trades"] == 5
    assert arms["D3"]["veto_count"] == 5
    assert arms["D3"]["early_exit_count"] == 5
    assert arms["D1"]["call_count"] == 10
    assert arms["D2"]["call_count"] == 20
    assert arms["D3"]["call_count"] == 25  # 2 calls on each veto + 3 on each trade

    # Every UTC day carries a positive paired delta, so the cluster bootstrap
    # CI for every incremental arm must exclude zero.
    for arm_name in ("D1", "D2", "D3"):
        arm = arms[arm_name]
        assert arm["ci_low_bps"] > 0.0
        assert arm["ci_high_bps"] >= arm["ci_low_bps"]
        assert arm["ci_low_bps"] <= arm["incremental_net_edge_bps"] <= arm["ci_high_bps"]

    # Deterministic recomputation, including the bootstrap seed.
    assert evaluate_rd04(snapshot) == evaluate_rd04(snapshot)
    assert evaluate_rd04(snapshot, bootstrap=50, seed=7)["arms"]["D1"]["ci_low_bps"] > 0.0


# ---------------------------------------------------------------------------
# 2. Strict arm isolation and exact cost inclusion
# ---------------------------------------------------------------------------


def test_rd04_arm_isolation_and_cost_inclusion() -> None:
    days = [f"2026-12-0{index}" for index in range(1, 6)]
    scenarios = [
        _scenario(
            index,
            day,
            realized=-100.0,
            early=-20.0,
            label="pass",
            catalyst_gold="authentic",
            macro_gold="aligned",
            thesis_gold="broken",
        )
        for index, day in enumerate(days)
    ]
    catalyst_calls = [
        _call(s["scenario_id"], "catalyst_authenticity", "authentic", latency_ms=10)
        for s in scenarios
    ]
    macro_calls = [
        _call(
            s["scenario_id"],
            "macro_regime_alignment",
            "misaligned",
            cost_usd="0.001",
            latency_ms=50,
        )
        for s in scenarios
    ]
    thesis_calls = [
        _call(
            s["scenario_id"],
            "thesis_integrity",
            "broken",
            cost_usd="0.002",
            latency_ms=90,
        )
        for s in scenarios
    ]
    all_calls = catalyst_calls + macro_calls + thesis_calls
    snapshot_all = _snapshot(scenarios, all_calls)
    snapshot_catalyst_only = _snapshot(scenarios, catalyst_calls)
    snapshot_no_thesis = _snapshot(scenarios, catalyst_calls + macro_calls)

    arms_all = evaluate_rd04(snapshot_all)["arms"]
    arms_catalyst_only = evaluate_rd04(snapshot_catalyst_only)["arms"]
    arms_no_thesis = evaluate_rd04(snapshot_no_thesis)["arms"]

    # D1 never reads macro or thesis calls, even when those calls are present
    # with a huge cost and a veto/exit choice.
    assert arms_all["D1"] == arms_catalyst_only["D1"]
    # D2 never reads thesis calls.
    assert arms_all["D2"] == arms_no_thesis["D2"]
    # D3 does not call thesis on a trade already vetoed by catalyst/macro.
    assert arms_all["D3"] == arms_no_thesis["D3"]

    d1 = arms_all["D1"]
    assert d1["n_trades"] == 5 and d1["veto_count"] == 0
    assert d1["call_count"] == 5
    assert d1["total_system1_cost_usd"] == "0.000030"
    assert d1["latency_p50_ms"] == 10 and d1["latency_p95_ms"] == 10

    d2 = arms_all["D2"]
    assert d2["n_trades"] == 0 and d2["veto_count"] == 5
    assert d2["call_count"] == 10
    assert d2["total_system1_cost_usd"] == "0.005030"
    assert d2["latency_p50_ms"] == 10
    assert d2["latency_p95_ms"] == 50

    d3 = arms_all["D3"]
    assert d3["n_trades"] == 0 and d3["veto_count"] == 5
    assert d3["early_exit_count"] == 0
    assert d3["call_count"] == 10
    assert d3["total_system1_cost_usd"] == "0.005030"
    assert d3["latency_p50_ms"] == 10
    assert d3["latency_p95_ms"] == 50

    # Now let the macro rubric allow the trade so D3 actually calls thesis.
    macro_aligned_calls = [
        _call(
            s["scenario_id"],
            "macro_regime_alignment",
            "aligned",
            cost_usd="0.001",
            latency_ms=50,
        )
        for s in scenarios
    ]
    snapshot_aligned = _snapshot(scenarios, catalyst_calls + macro_aligned_calls + thesis_calls)
    arms_aligned = evaluate_rd04(snapshot_aligned)["arms"]
    assert arms_aligned["D1"] == arms_all["D1"]  # macro never leaks into D1
    assert arms_aligned["D2"]["veto_count"] == 0
    assert arms_aligned["D2"]["call_count"] == 10
    d3_aligned = arms_aligned["D3"]
    assert d3_aligned["n_trades"] == 5
    assert d3_aligned["early_exit_count"] == 5
    assert d3_aligned["call_count"] == 15
    assert d3_aligned["total_system1_cost_usd"] == "0.015030"
    assert d3_aligned["latency_p50_ms"] == 50
    assert d3_aligned["latency_p95_ms"] == 90
    # Early exit at -20 beats holding to -100, so D3 must add edge over D2.
    assert d3_aligned["incremental_net_edge_bps"] > arms_aligned["D2"]["incremental_net_edge_bps"]


# ---------------------------------------------------------------------------
# 3. Honest inconclusive verdicts: small n, CI crossing zero, calibration fail
# ---------------------------------------------------------------------------


def test_rd04_and_rd06_emit_honest_inconclusive_when_small_n_or_ci_crosses_zero() -> None:
    # -- small n: both reports must emit the exact honest detail -------------
    days = [f"2026-12-0{index}" for index in range(1, 6)]
    scenarios = [
        _scenario(
            index,
            day,
            realized=-100.0,
            early=-20.0,
            label="reject",
            catalyst_gold="not_authentic",
            macro_gold="misaligned",
            thesis_gold="broken",
        )
        for index, day in enumerate(days)
    ]
    calls = _perfect_calls(scenarios)
    small = _snapshot(scenarios, calls, live_n=0)
    small_eval = evaluate_snapshot(small)
    assert small_eval["rd04"]["verdict"] == "inconclusive"
    assert small_eval["rd04"]["verdict_detail"] == INCONCLUSIVE_VERDICT_DETAIL
    assert small_eval["rd06"]["verdict"] == "inconclusive"
    assert small_eval["rd06"]["verdict_detail"] == INCONCLUSIVE_VERDICT_DETAIL
    assert INCONCLUSIVE_VERDICT_DETAIL in render_rd04_markdown(small, small_eval["rd04"])
    assert INCONCLUSIVE_VERDICT_DETAIL in render_rd06_markdown(small, small_eval["rd06"])

    # -- n >= 200 but a paired CI crosses zero: still inconclusive ----------
    mixed_scenarios: list[dict] = []
    mixed_calls: list[dict] = []
    for index, day in enumerate(days):
        blocked = index < 2
        scenario = _scenario(
            100 + index,
            day,
            realized=-100.0,
            early=-20.0,
            label="reject",
            catalyst_gold="not_authentic",
            macro_gold="misaligned",
            thesis_gold="broken",
        )
        mixed_scenarios.append(scenario)
        mixed_calls.append(
            _call(
                scenario["scenario_id"],
                "catalyst_authenticity",
                "not_authentic" if blocked else "authentic",
            )
        )
    mixed = _snapshot(
        mixed_scenarios, mixed_calls, live_n=MIN_LIVE_OOS_CALIBRATION_SAMPLES, synthetic=False
    )
    mixed_rd04 = evaluate_rd04(mixed)
    assert mixed_rd04["live_out_of_sample_n"] == MIN_LIVE_OOS_CALIBRATION_SAMPLES
    assert mixed_rd04["arms"]["D1"]["ci_low_bps"] <= 0.0
    assert mixed_rd04["verdict"] == "inconclusive"
    assert mixed_rd04["verdict_detail"] == INCONCLUSIVE_VERDICT_DETAIL
    assert any("CI includes zero" in reason for reason in mixed_rd04["verdict_reasons"])

    # -- n >= 200 but calibration fails (zero coverage): still inconclusive --
    abstain_calls = [
        _call(s["scenario_id"], "catalyst_authenticity", "abstain") for s in scenarios
    ]
    failing = _snapshot(
        scenarios, abstain_calls, live_n=MIN_LIVE_OOS_CALIBRATION_SAMPLES, synthetic=False
    )
    failing_rd06 = evaluate_rd06(failing)
    assert failing_rd06["n_decided"] == 0
    assert failing_rd06["coverage"] == 0.0
    assert failing_rd06["calibration_gate"]["passed"] is False
    assert failing_rd06["verdict"] == "inconclusive"
    assert failing_rd06["verdict_detail"] == INCONCLUSIVE_VERDICT_DETAIL

    # -- positive control: n >= 200, all 6 gates pass, CI excludes zero -----
    positive_scenarios: list[dict] = []
    positive_calls: list[dict] = []
    for index in range(MIN_LIVE_OOS_CALIBRATION_SAMPLES):
        day = days[index // 40]
        scenario = _scenario(
            1000 + index,
            day,
            realized=-100.0,
            early=-20.0,
            label="reject",
            catalyst_gold="not_authentic",
            macro_gold="misaligned",
            thesis_gold="broken",
        )
        positive_scenarios.append(scenario)
        # 39 of every 40 calls are correct at p=1.0; one is wrong at p=0.6.
        wrong = index % 40 == 39
        positive_calls.append(
            _call(
                scenario["scenario_id"],
                "catalyst_authenticity",
                "authentic" if wrong else "not_authentic",
                probabilities=(
                    {"authentic": 0.6, "not_authentic": 0.4, "abstain": 0.0}
                    if wrong
                    else {"authentic": 0.0, "not_authentic": 1.0, "abstain": 0.0}
                ),
            )
        )
    positive = _snapshot(
        positive_scenarios,
        positive_calls,
        live_n=MIN_LIVE_OOS_CALIBRATION_SAMPLES,
        synthetic=False,
    )
    positive_eval = evaluate_snapshot(positive)
    positive_rd04 = positive_eval["rd04"]
    positive_rd06 = positive_eval["rd06"]
    assert positive_rd04["verdict"] == "supported"
    assert positive_rd04["verdict_detail"] != INCONCLUSIVE_VERDICT_DETAIL
    assert positive_rd06["calibration_gate"]["passed"] is True
    assert positive_rd06["verdict"] == "calibrated"
    assert positive_rd06["verdict_detail"] != INCONCLUSIVE_VERDICT_DETAIL
    assert positive_rd06["brier_skill"] > 0.0
    assert positive_rd06["ece"] <= 0.10
    assert positive_rd06["coverage"] >= 0.70
    assert positive_rd06["ci_low"] > 0.0


# ---------------------------------------------------------------------------
# 4. Committed live capture schema + exact artifact recomputation
# ---------------------------------------------------------------------------


def test_committed_snapshot_schema_and_exact_artifact_recomputation() -> None:
    assert SNAPSHOT_FIXTURE.exists(), (
        f"missing committed snapshot {SNAPSHOT_FIXTURE}; the orchestrator must run "
        "ops/run_w5_system1_eval.py once after the rebase"
    )
    assert RD04_ARTIFACT.exists(), f"missing {RD04_ARTIFACT}; run ops/run_w5_system1_eval.py"
    assert RD06_ARTIFACT.exists(), f"missing {RD06_ARTIFACT}; run ops/run_w5_system1_eval.py"

    snapshot_text = SNAPSHOT_FIXTURE.read_text(encoding="utf-8")
    assert_no_secrets_in_text(snapshot_text)
    snapshot = json.loads(snapshot_text)
    for key in (
        "schema_version",
        "captured_at",
        "budget_cap_usd",
        "total_cost_usd",
        "corpus_digest",
        "scenarios",
        "calls",
        "live_out_of_sample_n",
        "is_live_api_synthetic_corpus_capture",
    ):
        assert key in snapshot, f"snapshot missing {key}"
    assert snapshot["schema_version"] == EVAL_SCHEMA_VERSION
    assert Decimal(str(snapshot["budget_cap_usd"])) == MAX_W5_EVAL_BUDGET_USD
    assert Decimal(str(snapshot["total_cost_usd"])) <= MAX_W5_EVAL_BUDGET_USD
    assert snapshot["live_out_of_sample_n"] == 0
    assert snapshot["is_live_api_synthetic_corpus_capture"] is True
    assert snapshot["corpus_digest"] == corpus_digest(snapshot["scenarios"])
    assert len(snapshot["scenarios"]) == 16
    assert len({scenario["trading_day"] for scenario in snapshot["scenarios"]}) >= 5
    assert {scenario["human_label"] for scenario in snapshot["scenarios"]} == {"pass", "reject"}
    assert snapshot["calls"], "snapshot must contain captured calls"
    for call in snapshot["calls"]:
        assert call["rubric_id"] in RUBRIC_IDS
        assert call["cost_usd"] is not None
    assert {call["rubric_id"] for call in snapshot["calls"]} == set(RUBRIC_IDS)
    assert datetime.fromisoformat(str(snapshot["captured_at"]).replace("Z", "+00:00"))

    evaluation = evaluate_snapshot(snapshot)
    rd04 = evaluation["rd04"]
    rd06 = evaluation["rd06"]
    assert rd04["verdict"] == "inconclusive"
    assert rd04["verdict_detail"] == INCONCLUSIVE_VERDICT_DETAIL
    assert rd06["verdict"] == "inconclusive"
    assert rd06["verdict_detail"] == INCONCLUSIVE_VERDICT_DETAIL

    rd04_text = render_rd04_markdown(snapshot, rd04)
    rd06_text = render_rd06_markdown(snapshot, rd06)
    assert_no_secrets_in_text(rd04_text)
    assert_no_secrets_in_text(rd06_text)
    assert INCONCLUSIVE_VERDICT_DETAIL in rd04_text
    assert INCONCLUSIVE_VERDICT_DETAIL in rd06_text
    assert "local-network" in rd04_text.lower()
    assert "local-network" in rd06_text.lower()
    assert "src.edge.all_in_round_trip_cost_bps" in rd04_text
    assert "typesafe/jev-1.14" in rd06_text
    assert "D-034" in rd06_text
    assert RD04_ARTIFACT.read_text(encoding="utf-8") == rd04_text
    assert RD06_ARTIFACT.read_text(encoding="utf-8") == rd06_text


# ---------------------------------------------------------------------------
# 5. Zero network calls anywhere in the offline evaluation suite
# ---------------------------------------------------------------------------


def test_rd04_rd06_suite_makes_zero_network_calls(monkeypatch) -> None:
    def _boom(*args, **kwargs):
        raise AssertionError("network/subprocess call attempted in offline RD-04/RD-06 suite")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)

    scenarios = build_eval_scenarios(RD01, RD08)
    assert len(scenarios) == 16
    assert len({scenario["trading_day"] for scenario in scenarios}) >= 5
    assert {scenario["human_label"] for scenario in scenarios} == {"pass", "reject"}
    assert build_eval_scenarios(RD01, RD08) == scenarios  # deterministic selection
    for scenario in scenarios:
        inputs = scenario["wave2_cost_inputs"]
        expected = DEFAULT_SYMBOL_COST_MODEL.all_in_round_trip_bps(
            spread_bps=inputs["spread_bps"],
            atr_bps=inputs["atr20_bps"],
            symbol=inputs["symbol"],
        )
        assert scenario["wave2_round_trip_cost_bps"] == pytest.approx(expected)
        for key in (
            "event_id",
            "source_url",
            "event_time",
            "available_at",
            "symbol",
            "title",
            "summary",
        ):
            assert scenario["catalyst_state"][key].strip()
    calls = _perfect_calls(scenarios)
    snapshot = _snapshot(scenarios, calls)
    evaluation = evaluate_snapshot(snapshot)
    assert render_rd04_markdown(snapshot, evaluation["rd04"]).startswith("# RD-04")
    assert render_rd06_markdown(snapshot, evaluation["rd06"]).startswith("# RD-06")
    assert_no_secrets_in_text(json.dumps(snapshot, sort_keys=True))

    # The secret guard itself fails closed on credential-shaped material.
    with pytest.raises(ValueError):
        assert_no_secrets_in_text("Authorization: Bearer sk-or-v1-abcdef")
    with pytest.raises(ValueError):
        assert_no_secrets_in_text("APCA_API_SECRET_KEY=not-a-real-key")
    assert_no_secrets_in_text("deterministic report text without credential material")


# ---------------------------------------------------------------------------
# 6. Ops capture script: injected mock transport, hard cap, throwaway ledger
# ---------------------------------------------------------------------------


def test_run_w5_system1_eval_offline_mock_transport_and_budget_cap(tmp_path) -> None:
    from ops.run_w5_system1_eval import (
        MAX_W5_EVAL_BUDGET_USD as OPS_CAP,
        run_w5_system1_eval,
    )

    assert OPS_CAP == Decimal("0.08")
    assert MAX_W5_EVAL_BUDGET_USD == OPS_CAP

    requests: list[str] = []

    def transport(url: str, headers: dict, body: str, timeout: float):
        assert url == SYSTEMONE_ENDPOINT
        assert headers["Authorization"].startswith("Bearer ")
        payload = json.loads(body)
        question_key = next(iter(payload["questions"]))
        probs = {
            "catalyst_authenticity": {
                "authentic": 0.8,
                "not_authentic": 0.1,
                "abstain": 0.1,
            },
            "macro_regime_alignment": {
                "aligned": 0.8,
                "misaligned": 0.1,
                "abstain": 0.1,
            },
            "thesis_integrity": {"intact": 0.8, "broken": 0.1, "abstain": 0.1},
        }[question_key]
        choice = max(probs, key=probs.get)
        requests.append(question_key)
        response = {
            "model": RD04_EXPECTED_RESOLVED_MODEL,
            "answers": {
                question_key: {
                    "type": "choice",
                    "choice": choice,
                    "probabilities": probs,
                    "confidence": 0.8,
                }
            },
            "usage": {"input_tokens": 300, "output_tokens": 1, "cost": 0.000006},
            "provider": RD04_PROVIDER,
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(response)

    # CLI-style cap rejection must happen before any client/ledger/network work.
    for bad_cap in (Decimal("0"), Decimal("-0.01"), Decimal("0.081"), Decimal("1")):
        with pytest.raises(ValueError):
            run_w5_system1_eval(
                snapshot_out=tmp_path / "bad.json",
                rd04_out=tmp_path / "bad-rd04.md",
                rd06_out=tmp_path / "bad-rd06.md",
                max_budget_usd=bad_cap,
                transport=transport,
                api_key="offline-test-key",
            )
    assert requests == []
    assert not (tmp_path / "bad.json").exists()

    snapshot_path = tmp_path / "w5_system1_snapshot.json"
    rd04_path = tmp_path / "RD-04-system1-edge.md"
    rd06_path = tmp_path / "RD-06-system1-models.md"
    snapshot = run_w5_system1_eval(
        snapshot_out=snapshot_path,
        rd04_out=rd04_path,
        rd06_out=rd06_path,
        max_budget_usd=MAX_W5_EVAL_BUDGET_USD,
        transport=transport,
        api_key="offline-test-key",
    )
    assert len(requests) == 16 * 3
    assert len(snapshot["calls"]) == 16 * 3
    assert all(call["schema_valid"] for call in snapshot["calls"])
    assert snapshot["capture_error_count"] == 0
    assert snapshot["live_out_of_sample_n"] == 0
    assert snapshot["is_live_api_synthetic_corpus_capture"] is True
    assert Decimal(snapshot["total_cost_usd"]) <= MAX_W5_EVAL_BUDGET_USD
    assert Decimal(snapshot["total_cost_usd"]) == Decimal("0.000288")
    assert snapshot["model"]["requested_model_id"] == SYSTEMONE_DEFAULT_MODEL

    snapshot_text = snapshot_path.read_text(encoding="utf-8")
    rd04_text = rd04_path.read_text(encoding="utf-8")
    rd06_text = rd06_path.read_text(encoding="utf-8")
    assert_no_secrets_in_text(snapshot_text)
    assert_no_secrets_in_text(rd04_text)
    assert_no_secrets_in_text(rd06_text)
    assert "offline-test-key" not in snapshot_text
    assert INCONCLUSIVE_VERDICT_DETAIL in rd04_text
    assert INCONCLUSIVE_VERDICT_DETAIL in rd06_text

    # Exact recomputation from the committed snapshot bytes.
    evaluation = evaluate_snapshot(json.loads(snapshot_text))
    assert render_rd04_markdown(json.loads(snapshot_text), evaluation["rd04"]) == rd04_text
    assert render_rd06_markdown(json.loads(snapshot_text), evaluation["rd06"]) == rd06_text

    # A schema error and an HTTP failure are recorded cleanly, never raised
    # through the capture loop and never charged a fabricated cost.
    flaky = {"count": 0}

    def flaky_transport(url: str, headers: dict, body: str, timeout: float):
        payload = json.loads(body)
        question_key = next(iter(payload["questions"]))
        flaky["count"] += 1
        if flaky["count"] == 1:
            bad = {
                "model": RD04_EXPECTED_RESOLVED_MODEL,
                "answers": {
                    question_key: {
                        "type": "choice",
                        "choice": "authentic",
                        "probabilities": {"authentic": 0.5, "not_authentic": 0.5},
                    }
                },
                "usage": {"input_tokens": 300, "output_tokens": 1, "cost": 0.000006},
                "provider": RD04_PROVIDER,
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(bad)
        if flaky["count"] == 2:
            return 500, {"Content-Type": "application/json"}, '{"error": "upstream"}'
        return transport(url, headers, body, timeout)

    flaky_snapshot = run_w5_system1_eval(
        snapshot_out=tmp_path / "flaky.json",
        rd04_out=tmp_path / "flaky-rd04.md",
        rd06_out=tmp_path / "flaky-rd06.md",
        max_budget_usd=MAX_W5_EVAL_BUDGET_USD,
        transport=flaky_transport,
        api_key="offline-test-key",
    )
    assert len(flaky_snapshot["calls"]) == 48
    assert flaky_snapshot["capture_error_count"] == 2
    assert sum(1 for call in flaky_snapshot["calls"] if not call["schema_valid"]) == 2
    assert [call["error"] for call in flaky_snapshot["calls"] if not call["schema_valid"]] == [
        "SystemOneSchemaError",
        "SystemOneUnavailableError",
    ]
    assert Decimal(flaky_snapshot["total_cost_usd"]) == Decimal("0.000276")
    flaky_eval = evaluate_snapshot(flaky_snapshot)
    assert render_rd04_markdown(flaky_snapshot, flaky_eval["rd04"]) == (tmp_path / "flaky-rd04.md").read_text(encoding="utf-8")
    assert render_rd06_markdown(flaky_snapshot, flaky_eval["rd06"]) == (tmp_path / "flaky-rd06.md").read_text(encoding="utf-8")
    assert_no_secrets_in_text((tmp_path / "flaky.json").read_text(encoding="utf-8"))

    # The throwaway ledger must leave no *.db anywhere in the repository.
    assert not list(PROJECT_ROOT.rglob("*.db"))
    assert not list(tmp_path.rglob("*.db"))
