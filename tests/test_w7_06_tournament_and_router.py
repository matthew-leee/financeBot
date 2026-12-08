"""SPEC-W7-06 offline tests: capital router, live-arm latch, graduation
gate, read-only tournament, AST guard, service unit and watchdog wiring.

100% offline: ledgers live under ``tmp_path``; no live/paper network
calls; no ``*.db`` artifacts are left in the repository tree.
"""

from __future__ import annotations

import ast
import configparser
import importlib.util
import json
import math
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.capital_router import (
    CapitalAllocation,
    VENUE_CAPS,
    allocate_capital,
    tier_base_weights,
    tilt_factor,
    validate_weights,
    venue_totals,
)
from src.venues.live import (
    BaseLiveAdapter,
    LiveArmError,
    LiveArmReceipt,
    LiveArmVerification,
    arm_env_name,
    require_live_arm,
    verify_live_arm,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


graduation_gate = _load_module("graduation_gate_w706", PROJECT_ROOT / "ops" / "graduation_gate.py")
tournament = _load_module("offensive_tournament_w706", PROJECT_ROOT / "ops" / "offensive_tournament.py")
watchdog = _load_module("watchdog_w706", PROJECT_ROOT / "ops" / "watchdog.py")


def _weights_sum(alloc: CapitalAllocation) -> float:
    return sum(alloc.weights.values())


# ---------------------------------------------------------------------------
# 1. Equity-tier splits
# ---------------------------------------------------------------------------


def test_tier1_1000_split_paper_active_and_no_sgov():
    alloc = allocate_capital(1000.0)
    assert alloc.tier == "tier_1"
    assert alloc.weights["polymarket"] == pytest.approx(0.30)
    assert alloc.weights["kalshi"] == pytest.approx(0.25)
    assert alloc.weights["hl_carry"] == pytest.approx(0.20)
    assert alloc.weights["hl_tsmom"] == pytest.approx(0.20)
    assert alloc.weights["reserve"] == pytest.approx(0.05)
    assert alloc.weights["alpaca"] == pytest.approx(0.0)
    assert alloc.alpaca_paper_active is True
    assert alloc.alpaca_live_active is False
    assert alloc.sgov_idle_cash_enabled is False
    assert _weights_sum(alloc) == pytest.approx(1.0, abs=1e-9)
    totals = venue_totals(alloc.weights)
    assert totals["PM"] == pytest.approx(0.55)
    assert totals["HL"] == pytest.approx(0.40)
    assert totals["Alpaca"] == pytest.approx(0.0)


def test_tier2_3000_graduated_split():
    alloc = allocate_capital(3000.0, alpaca_graduated=True)
    assert alloc.tier == "tier_2"
    totals = venue_totals(alloc.weights)
    assert totals["PM"] == pytest.approx(0.45)
    assert totals["HL"] == pytest.approx(0.35)
    assert totals["Alpaca"] == pytest.approx(0.20)
    assert alloc.alpaca_live_active is True
    assert _weights_sum(alloc) == pytest.approx(1.0, abs=1e-9)


def test_tier2_3000_ungraduated_redistribution_respects_caps():
    alloc = allocate_capital(3000.0, alpaca_graduated=False)
    assert alloc.weights["alpaca"] == pytest.approx(0.0)
    assert alloc.alpaca_live_active is False
    assert alloc.alpaca_paper_active is True
    totals = venue_totals(alloc.weights)
    assert totals["PM"] == pytest.approx(0.45 / 0.80)
    assert totals["HL"] == pytest.approx(0.35 / 0.80)
    assert totals["PM"] <= VENUE_CAPS["PM"] + 1e-9
    assert totals["HL"] <= VENUE_CAPS["HL"] + 1e-9
    assert _weights_sum(alloc) == pytest.approx(1.0, abs=1e-9)


def test_tier3_10000_graduated_and_ungraduated():
    graduated = allocate_capital(10000.0, alpaca_graduated=True)
    totals = venue_totals(graduated.weights)
    assert totals["PM"] == pytest.approx(0.35)
    assert totals["HL"] == pytest.approx(0.35)
    assert totals["Alpaca"] == pytest.approx(0.30)
    assert graduated.sgov_idle_cash_enabled is False
    ungraduated = allocate_capital(10000.0, alpaca_graduated=False)
    utotals = venue_totals(ungraduated.weights)
    # 35/70 would give HL 0.50 > cap 0.45, so HL clips and PM takes rest.
    assert utotals["HL"] == pytest.approx(0.45)
    assert utotals["PM"] == pytest.approx(0.55)
    assert utotals["Alpaca"] == pytest.approx(0.0)
    assert _weights_sum(ungraduated) == pytest.approx(1.0, abs=1e-9)


def test_tier4_25000_sgov_enabled_vs_10000_disabled():
    alloc = allocate_capital(25000.0, alpaca_graduated=True)
    assert alloc.tier == "tier_4"
    assert alloc.sgov_idle_cash_enabled is True
    totals = venue_totals(alloc.weights)
    assert totals["PM"] == pytest.approx(0.25)
    assert totals["HL"] == pytest.approx(0.35)
    assert totals["Alpaca"] == pytest.approx(0.40)
    assert allocate_capital(10000.0).sgov_idle_cash_enabled is False
    assert allocate_capital(24999.0).sgov_idle_cash_enabled is False


def test_equity_fail_closed():
    for bad in (None, True, float("nan"), float("inf"), 0.0, -100.0, 999.99, "1000"):
        with pytest.raises(ValueError):
            allocate_capital(bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Dynamic tilt, capacity, regime throttle, caps, demotion
# ---------------------------------------------------------------------------


def test_tilt_factor_clips_exp_2g():
    assert tilt_factor(0.0) == pytest.approx(1.0)
    assert tilt_factor(2.0) == pytest.approx(1.5)  # huge positive clips high
    assert tilt_factor(-2.0) == pytest.approx(0.5)  # huge negative clips low
    assert tilt_factor(0.1) == pytest.approx(math.exp(0.2))
    with pytest.raises(ValueError):
        tilt_factor(float("nan"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        tilt_factor(True)  # type: ignore[arg-type]


def test_dynamic_tilt_boosts_positive_ghat():
    base = allocate_capital(1000.0)
    tilted = allocate_capital(1000.0, g_hat_28d={"polymarket": 0.1})
    assert tilted.weights["polymarket"] > base.weights["polymarket"]
    # Reserve share is preserved across tilt (no cap breach at this tilt).
    assert tilted.weights["reserve"] == pytest.approx(base.weights["reserve"])
    assert _weights_sum(tilted) == pytest.approx(1.0, abs=1e-9)


def test_capacity_clip_routes_excess_to_uncapped_or_reserve():
    # Cap Polymarket at $100 of $1000 (10%); base is 30%.
    alloc = allocate_capital(1000.0, capacities={"polymarket": 100.0})
    assert alloc.weights["polymarket"] == pytest.approx(0.10)
    assert alloc.allocations_usd["polymarket"] == pytest.approx(100.0)
    assert _weights_sum(alloc) == pytest.approx(1.0, abs=1e-9)
    totals = venue_totals(alloc.weights)
    assert totals["PM"] <= VENUE_CAPS["PM"] + 1e-9
    # Zero capacity pins the sleeve to 0 and never exceeds the cap.
    zeroed = allocate_capital(1000.0, capacities={"kalshi": 0.0})
    assert zeroed.weights["kalshi"] == pytest.approx(0.0)
    assert _weights_sum(zeroed) == pytest.approx(1.0, abs=1e-9)
    with pytest.raises(ValueError):
        allocate_capital(1000.0, capacities={"polymarket": -1.0})
    with pytest.raises(ValueError):
        allocate_capital(1000.0, capacities={"polymarket": float("nan")})  # type: ignore[dict-item]


def test_regime_throttle_down_and_up_respects_limits():
    down = allocate_capital(1000.0, regime_throttle=0.7)
    # 95% live * 0.7 = 66.5% live, reserve = 33.5%.
    assert _weights_sum(down) == pytest.approx(1.0, abs=1e-9)
    live = sum(down.weights[s] for s in ("polymarket", "kalshi", "hl_carry", "hl_tsmom", "alpaca"))
    assert live == pytest.approx(0.95 * 0.7)
    assert down.weights["reserve"] == pytest.approx(1.0 - live)
    up = allocate_capital(1000.0, regime_throttle=1.2)
    assert _weights_sum(up) == pytest.approx(1.0, abs=1e-9)
    # With 5% reserve, 1.2x only lifts live to 100%; excess clamped to 1.0.
    live_up = sum(up.weights[s] for s in ("polymarket", "kalshi", "hl_carry", "hl_tsmom", "alpaca"))
    assert live_up == pytest.approx(1.0)
    assert up.weights["reserve"] == pytest.approx(0.0)
    # Out-of-band throttle is clipped to [0.7, 1.2], not raised.
    clipped = allocate_capital(1000.0, regime_throttle=5.0)
    assert clipped.regime_throttle == pytest.approx(1.2)
    for bad in (None, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            allocate_capital(1000.0, regime_throttle=bad)  # type: ignore[arg-type]


def test_hard_venue_caps_enforced_after_extreme_tilt():
    alloc = allocate_capital(
        3000.0,
        g_hat_28d={"polymarket": 5.0, "kalshi": 5.0, "hl_carry": -5.0, "hl_tsmom": -5.0},
        alpaca_graduated=True,
    )
    totals = venue_totals(alloc.weights)
    assert totals["PM"] <= VENUE_CAPS["PM"] + 1e-9
    assert totals["HL"] <= VENUE_CAPS["HL"] + 1e-9
    assert totals["Alpaca"] <= VENUE_CAPS["Alpaca"] + 1e-9
    assert all(v >= -1e-9 for v in alloc.weights.values())
    assert _weights_sum(alloc) == pytest.approx(1.0, abs=1e-9)


def test_single_sleeve_drawdown_demotion():
    alloc = allocate_capital(1000.0, drawdowns={"polymarket": -0.30})
    assert alloc.demoted_sleeves == ("polymarket",)
    assert alloc.weights["polymarket"] == pytest.approx(0.0)
    assert _weights_sum(alloc) == pytest.approx(1.0, abs=1e-9)
    # -29% does not demote.
    keep = allocate_capital(1000.0, drawdowns={"polymarket": -0.29})
    assert keep.demoted_sleeves == ()
    assert keep.weights["polymarket"] > 0.0
    # Alias keyword works identically.
    alias = allocate_capital(1000.0, drawdown_pct={"kalshi": -0.45})
    assert alias.weights["kalshi"] == pytest.approx(0.0)
    # All live demoted parks everything in reserve.
    parked = allocate_capital(
        1000.0,
        drawdowns={"polymarket": -0.9, "kalshi": -0.9, "hl_carry": -0.9, "hl_tsmom": -0.9},
    )
    assert parked.weights["reserve"] == pytest.approx(1.0)
    with pytest.raises(ValueError):
        allocate_capital(1000.0, drawdowns={"polymarket": float("nan")})  # type: ignore[dict-item]


# ---------------------------------------------------------------------------
# 3. LiveArm dual latch
# ---------------------------------------------------------------------------


def _graduation_report(*, engine_verdict: str = "GRADUATE_LIVE"):
    verdicts = {e: "CONTINUE_PAPER" for e in graduation_gate.ENGINE_IDS}
    verdicts["1A"] = engine_verdict
    fake = {
        e: graduation_gate.EngineGraduationVerdict(e, verdicts[e], ("test",))
        for e in graduation_gate.ENGINE_IDS
    }
    return graduation_gate.GraduationGateReport(engines=fake, generated_at=NOW.isoformat())


def _write_arm(tmp_path: Path, *, engine="1A", venue="polymarket", verdict="GRADUATE_LIVE", sha="a" * 64, owner="owner", approved="2026-12-06T12:00:00+00:00"):
    path = tmp_path / f"{engine}.json"
    path.write_text(
        json.dumps(
            {
                "engine_id": engine,
                "venue": venue,
                "verdict": verdict,
                "owner_approved_by": owner,
                "approved_at": approved,
                "graduation_receipt_sha256": sha,
            }
        ),
        encoding="utf-8",
    )
    return path


def _env(venue="polymarket", value="true"):
    return {arm_env_name(venue): value}


def test_arm_env_name_and_receipt_shape():
    assert arm_env_name("polymarket") == "FINANCEBOT_LIVE_POLYMARKET_ARMED"
    assert arm_env_name(" alpaca ") == "FINANCEBOT_LIVE_ALPACA_ARMED"
    receipt = LiveArmReceipt("1A", "polymarket", "GRADUATE_LIVE", "owner", "t", "b" * 64)
    assert receipt.graduation_receipt_sha256 == "b" * 64
    with pytest.raises(ValueError):
        LiveArmReceipt("1A", "polymarket", "GRADUATE_LIVE", "", "t", "b" * 64)
    with pytest.raises(ValueError):
        LiveArmReceipt("1A", "polymarket", "GRADUATE_LIVE", "o", "t", "not-hex")


def test_valid_dual_latch_passes(tmp_path):
    report = _graduation_report()
    arm = _write_arm(tmp_path, sha=report.receipt_sha256)
    verification = verify_live_arm(
        "1A", "polymarket", arm_file_path=arm,
        graduation_receipt=report.to_dict(), env=_env(),
    )
    assert isinstance(verification, LiveArmVerification)
    assert verification.armed is True
    assert verification.reasons == ()
    asserted = require_live_arm(
        "1A", "polymarket", arm_file_path=arm,
        graduation_receipt=report.to_dict(), env=_env(),
    )
    assert asserted.armed is True


def test_arm_missing_env_and_wrong_values_fail(tmp_path):
    report = _graduation_report()
    arm = _write_arm(tmp_path, sha=report.receipt_sha256)
    assert verify_live_arm("1A", "polymarket", arm_file_path=arm, graduation_receipt=report.to_dict(), env={}).armed is False
    for value in ("1", "false", "TRUE", "True", "yes", ""):
        verification = verify_live_arm(
            "1A", "polymarket", arm_file_path=arm,
            graduation_receipt=report.to_dict(), env=_env(value=value),
        )
        assert verification.armed is False, value
    with pytest.raises(LiveArmError):
        require_live_arm("1A", "polymarket", arm_file_path=arm, graduation_receipt=report.to_dict(), env={})


def test_arm_missing_corrupt_tampered_and_wrong_verdict_fail(tmp_path):
    report = _graduation_report()
    # Missing file.
    assert verify_live_arm("1A", "polymarket", arm_file_path=tmp_path / "nope.json", env=_env()).armed is False
    # Corrupt JSON.
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert verify_live_arm("1A", "polymarket", arm_file_path=corrupt, env=_env()).armed is False
    # Tampered hash (arm sha != receipt sha).
    tampered = _write_arm(tmp_path, sha="c" * 64)
    assert verify_live_arm("1A", "polymarket", arm_file_path=tampered, graduation_receipt=report.to_dict(), env=_env()).armed is False
    # Non-graduate arm verdict.
    for verdict in ("CONTINUE_PAPER", "KILL_AND_REBUILD"):
        arm = _write_arm(tmp_path, verdict=verdict, sha=report.receipt_sha256)
        assert verify_live_arm("1A", "polymarket", arm_file_path=arm, graduation_receipt=report.to_dict(), env=_env()).armed is False
    # Receipt engine verdict not graduate.
    bad_report = _graduation_report(engine_verdict="CONTINUE_PAPER")
    arm = _write_arm(tmp_path, sha=bad_report.receipt_sha256)
    assert verify_live_arm("1A", "polymarket", arm_file_path=arm, graduation_receipt=bad_report.to_dict(), env=_env()).armed is False


def test_arm_mismatched_engine_venue_and_empty_owner_fail(tmp_path):
    report = _graduation_report()
    assert verify_live_arm("1A", "polymarket", arm_file_path=_write_arm(tmp_path, engine="2A", sha=report.receipt_sha256), graduation_receipt=report.to_dict(), env=_env()).armed is False
    assert verify_live_arm("1A", "polymarket", arm_file_path=_write_arm(tmp_path, venue="kalshi", sha=report.receipt_sha256), graduation_receipt=report.to_dict(), env=_env()).armed is False
    assert verify_live_arm("1A", "polymarket", arm_file_path=_write_arm(tmp_path, owner="  ", sha=report.receipt_sha256), graduation_receipt=report.to_dict(), env=_env()).armed is False


def test_base_live_adapter_is_abstract():
    with pytest.raises(TypeError):
        BaseLiveAdapter()  # type: ignore[abstract]
    for method in ("venue_name", "is_armed", "fetch_balances", "fetch_positions", "submit_order", "cancel_order", "reconcile"):
        assert hasattr(BaseLiveAdapter, method), method
    assert BaseLiveAdapter.__abstractmethods__ == {
        "venue_name", "is_armed", "fetch_balances", "fetch_positions",
        "submit_order", "cancel_order", "reconcile",
    }
    assert arm_env_name("alpaca") == "FINANCEBOT_LIVE_ALPACA_ARMED"


# ---------------------------------------------------------------------------
# 4. Graduation gate
# ---------------------------------------------------------------------------

GOOD_1A = {"verified_opportunities": 25, "days_observed": 14, "unrecovered_leg_failures": 0, "fill_integrity": 0.95, "net_pnl_usd": 10.0}
GOOD_1B = {"resolved_contracts": 50, "bss": 0.05, "net_pnl_usd": 10.0}
GOOD_2A = {"days_observed": 25, "hourly_ticks": 600, "net_annualized_yield": 0.15, "liquidations": 0, "max_drawdown": 0.05}
GOOD_2B = {"replay_completed": True, "replay_ci_low": 0.01, "live_paper_round_trips": 30, "net_expectancy": 1.0, "max_drawdown": 0.08}
GOOD_3 = {"replay_events": 120, "replay_ci_low": 0.01, "live_paper_round_trips": 20, "days_observed": 25, "slippage_bps": 10.0, "net_pnl_usd": 10.0}


@pytest.mark.parametrize(
    "engine,good,continue_,kill",
    [
        ("1A", GOOD_1A,
         {"verified_opportunities": 5, "days_observed": 3, "unrecovered_leg_failures": 0, "fill_integrity": 0.95, "net_pnl_usd": 10.0},
         {"verified_opportunities": 25, "days_observed": 14, "unrecovered_leg_failures": 1, "fill_integrity": 0.95, "net_pnl_usd": 10.0}),
        ("1B", GOOD_1B,
         {"resolved_contracts": 10, "bss": 0.05, "net_pnl_usd": 10.0},
         {"resolved_contracts": 50, "bss": 0.0, "net_pnl_usd": 10.0}),
        ("2A", GOOD_2A,
         {"days_observed": 5, "hourly_ticks": 600, "net_annualized_yield": 0.15, "liquidations": 0, "max_drawdown": 0.05},
         {"days_observed": 25, "hourly_ticks": 600, "net_annualized_yield": 0.15, "liquidations": 1, "max_drawdown": 0.05}),
        ("2B", GOOD_2B,
         {"replay_completed": False, "replay_ci_low": 0.01, "live_paper_round_trips": 5, "net_expectancy": 1.0, "max_drawdown": 0.08},
         {"replay_completed": True, "replay_ci_low": 0.01, "live_paper_round_trips": 30, "net_expectancy": 1.0, "max_drawdown": 0.15}),
        ("3", GOOD_3,
         {"replay_events": 10, "replay_ci_low": 0.01, "live_paper_round_trips": 20, "days_observed": 25, "slippage_bps": 10.0, "net_pnl_usd": 10.0},
         {"replay_events": 120, "replay_ci_low": -0.01, "live_paper_round_trips": 20, "days_observed": 25, "slippage_bps": 10.0, "net_pnl_usd": 10.0}),
    ],
)
def test_graduation_gate_verdicts(engine, good, continue_, kill):
    assert graduation_gate.evaluate_engine(engine, good).verdict == "GRADUATE_LIVE"
    assert graduation_gate.evaluate_engine(engine, continue_).verdict == "CONTINUE_PAPER"
    assert graduation_gate.evaluate_engine(engine, kill).verdict == "KILL_AND_REBUILD"


def test_graduation_gate_more_kill_and_continue_branches():
    assert graduation_gate.evaluate_engine("1A", {**GOOD_1A, "net_pnl_usd": 0.0}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("1A", {**GOOD_1A, "fill_integrity": 0.8}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("1B", {**GOOD_1B, "net_pnl_usd": -1.0}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("2A", {**GOOD_2A, "max_drawdown": 0.09}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("2A", {**GOOD_2A, "net_annualized_yield": 0.05}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("2B", {**GOOD_2B, "replay_ci_low": -0.01}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("2B", {**GOOD_2B, "net_expectancy": 0.0}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("3", {**GOOD_3, "slippage_bps": 30.0}).verdict == "KILL_AND_REBUILD"
    assert graduation_gate.evaluate_engine("3", {**GOOD_3, "net_pnl_usd": 0.0}).verdict == "KILL_AND_REBUILD"
    # Incomplete replay (not completed) with ci<=0 stays paper, not killed.
    assert graduation_gate.evaluate_engine(
        "2B", {"replay_completed": False, "replay_ci_low": -0.05, "live_paper_round_trips": 30, "net_expectancy": 1.0, "max_drawdown": 0.08}
    ).verdict == "CONTINUE_PAPER"


def test_graduation_gate_fail_closed_and_deterministic_receipt():
    for bad in (
        {**GOOD_1A, "net_pnl_usd": float("nan")},
        {**GOOD_1A, "net_pnl_usd": True},
        {k: v for k, v in GOOD_1A.items() if k != "fill_integrity"},
    ):
        assert graduation_gate.evaluate_engine("1A", bad).verdict == "CONTINUE_PAPER"
    full = {"1A": GOOD_1A, "1B": GOOD_1B, "2A": GOOD_2A, "2B": GOOD_2B, "3": GOOD_3}
    report_a = graduation_gate.evaluate_graduation_gate(full, generated_at="2026-01-01T00:00:00+00:00")
    report_b = graduation_gate.evaluate_graduation_gate(full, generated_at="2027-01-01T00:00:00+00:00")
    assert report_a.receipt_sha256 == report_b.receipt_sha256
    assert len(report_a.receipt_sha256) == 64
    assert all(report_a.engines[e].verdict == "GRADUATE_LIVE" for e in graduation_gate.ENGINE_IDS)
    # Tampered receipt object refuses construction with a bogus hash.
    with pytest.raises(ValueError):
        graduation_gate.GraduationGateReport(engines=report_a.engines, receipt_sha256="0" * 64)


def test_graduation_receipt_round_trip_covers_each_engine(tmp_path):
    full = {"1A": GOOD_1A, "1B": GOOD_1B, "2A": GOOD_2A, "2B": GOOD_2B, "3": GOOD_3}
    report = graduation_gate.evaluate_graduation_gate(full)
    cases = [
        ("1A", "polymarket"),
        ("1B", "polymarket"),
        ("2A", "hyperliquid"),
        ("2B", "hyperliquid"),
        ("3", "alpaca"),
    ]
    for engine, venue in cases:
        arm = tmp_path / f"{engine}.json"
        arm.write_text(
            json.dumps(
                {
                    "engine_id": engine,
                    "venue": venue,
                    "verdict": "GRADUATE_LIVE",
                    "owner_approved_by": "owner",
                    "approved_at": "2026-12-06T12:00:00+00:00",
                    "graduation_receipt_sha256": report.receipt_sha256,
                }
            ),
            encoding="utf-8",
        )
        verification = verify_live_arm(
            engine, venue, arm_file_path=arm,
            graduation_receipt=report.to_dict(), env={arm_env_name(venue): "true"},
        )
        assert verification.armed is True, (engine, verification.reasons)


def test_graduation_gate_cli_refuses_force(tmp_path, capsys):
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"engines": {"1A": GOOD_1A}}), encoding="utf-8")
    assert graduation_gate.main(["--inputs", str(inputs), "--force"]) == 2
    assert graduation_gate.main(["--inputs", str(inputs), "--override"]) == 2
    output = tmp_path / "out.json"
    assert graduation_gate.main(["--inputs", str(inputs), "--output-json", str(output)]) == 0
    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["engines"]["1A"]["verdict"] == "GRADUATE_LIVE"
    assert len(document["receipt_sha256"]) == 64


# ---------------------------------------------------------------------------
# 5. Tournament (read-only, missing, corrupt)
# ---------------------------------------------------------------------------


def _create_real_ledgers(tmp_path: Path) -> Path:
    models = tmp_path / "models"
    models.mkdir()
    scoring = models / "scoring.db"
    conn = sqlite3.connect(str(scoring))
    conn.execute(
        "CREATE TABLE scores (market_id TEXT, model_prob REAL, market_prob_at_entry REAL, outcome INTEGER, "
        "brier_model REAL, brier_market REAL, log_loss_model REAL, log_loss_market REAL, brier_skill REAL, "
        "paper_pnl REAL, fees REAL, intel_cost REAL, resolved_at TEXT, score_version TEXT, side TEXT)"
    )
    conn.execute(
        "INSERT INTO scores VALUES ('m1',0.9,0.6,1,0.01,0.16,0.1,0.5,0.05,12.5,0.5,1.0,'2026-12-01T00:00:00+00:00','v1','YES')"
    )
    conn.commit()
    conn.close()
    hl = models / "hl_paper.db"
    conn = sqlite3.connect(str(hl))
    conn.execute(
        "CREATE TABLE hl_sleeve_state (sleeve TEXT, live_eligible INTEGER, live_weight REAL, capital_usd REAL, realized_pnl_usd REAL, fees_usd REAL, funding_usd REAL, round_trips INTEGER, updated_at TEXT)"
    )
    conn.execute(
        "INSERT INTO hl_sleeve_state VALUES ('2A',1,0.5,500.0,7.5,1.0,2.0,3,'2026-12-01T00:00:00+00:00')"
    )
    conn.execute(
        "CREATE TABLE hl_positions (position_id TEXT, sleeve TEXT, coin TEXT, side TEXT, status TEXT, live_eligible INTEGER, entry_ts TEXT, entry_price REAL, quantity REAL, notional_usd REAL, leverage REAL, margin_mode TEXT, entry_fee_bps REAL)"
    )
    conn.execute("INSERT INTO hl_positions VALUES ('p1','2A','BTC','LONG','CLOSED',1,'2026-12-01T00:00:00+00:00',100.0,1.0,100.0,1.0,'isolated',1.5)")
    conn.commit()
    conn.close()
    acct = models / "account_ledger.paper.db"
    conn = sqlite3.connect(str(acct))
    conn.execute("CREATE TABLE transactions (tx_id TEXT, cash_delta TEXT)")
    conn.execute("INSERT INTO transactions VALUES ('t1','10.0')")
    conn.execute("CREATE TABLE activities (activity_id TEXT)")
    conn.execute("INSERT INTO activities VALUES ('a1')")
    conn.commit()
    conn.close()
    llm = models / "llm_budget.db"
    conn = sqlite3.connect(str(llm))
    conn.execute("CREATE TABLE budget_days (day TEXT, limit_usd TEXT, spent_usd TEXT, reserved_usd TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO budget_days VALUES ('2026-12-01','0.15','0.03','0.0','2026-12-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    sys1 = models / "system1_budget.db"
    conn = sqlite3.connect(str(sys1))
    conn.execute("CREATE TABLE budget_days (day TEXT, limit_usd TEXT, spent_usd TEXT, reserved_usd TEXT, updated_at TEXT)")
    conn.execute("INSERT INTO budget_days VALUES ('2026-12-01','0.05','0.02','0.0','2026-12-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    return models


def _file_digest(path: Path) -> str:
    import hashlib as _hashlib

    return _hashlib.sha256(path.read_bytes()).hexdigest()


def test_tournament_reads_real_ledgers_without_mutating(tmp_path):
    models = _create_real_ledgers(tmp_path)
    before = {p.name: (_file_digest(p), p.stat().st_mtime_ns, p.stat().st_size) for p in models.iterdir()}
    scorecard = tournament.build_scorecard(models, now=NOW)
    after = {p.name: (_file_digest(p), p.stat().st_mtime_ns, p.stat().st_size) for p in models.iterdir()}
    assert before == after
    assert len(scorecard.scorecard_sha256) == 64
    by_key = {l.key: l for l in scorecard.ledgers}
    assert by_key["scoring"].status == "ok"
    assert by_key["scoring"].table_counts["scores"] == 1
    assert by_key["hl_paper"].status == "ok"
    assert by_key["hl_paper"].extra["hl_positions_breakdown"] == {"2A:CLOSED": 1}
    assert by_key["account_ledger_paper"].status == "ok"
    assert scorecard.c_intel_usd == pytest.approx(0.05)
    assert scorecard.engines["1B"]["observations"] == pytest.approx(1)
    # Deterministic hash excludes generated_at.
    again = tournament.build_scorecard(models, now=NOW + timedelta(days=1))
    assert again.scorecard_sha256 == scorecard.scorecard_sha256
    assert before == {p.name: (_file_digest(p), p.stat().st_mtime_ns, p.stat().st_size) for p in models.iterdir()}


def test_tournament_missing_and_corrupt(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    scorecard = tournament.build_scorecard(models, now=NOW)
    assert all(l.present is False and l.status == "missing" for l in scorecard.ledgers)
    assert all(l.extra["observations"] == 0 for l in scorecard.ledgers)
    corrupt = models / "scoring.db"
    corrupt.write_bytes(b"this is not sqlite at all" * 100)
    scorecard2 = tournament.build_scorecard(models, now=NOW)
    by_key = {l.key: l for l in scorecard2.ledgers}
    assert by_key["scoring"].present is True
    assert by_key["scoring"].status == "corrupt"
    assert by_key["scoring"].error
    assert by_key["scoring"].extra["observations"] == 0
    # A read-only open never creates a missing file.
    assert not (models / "hl_paper.db").exists()


def test_tournament_cli_once_json_and_markdown(tmp_path):
    models = _create_real_ledgers(tmp_path)
    output_json = tmp_path / "card.json"
    output_md = tmp_path / "card.md"
    assert tournament.main(["--once", "--models-dir", str(models), "--output-json", str(output_json), "--output-md", str(output_md)]) == 0
    document = json.loads(output_json.read_text(encoding="utf-8"))
    assert len(document["scorecard_sha256"]) == 64
    assert any(l["key"] == "scoring" for l in document["ledgers"])
    assert "scorecard_sha256" in output_md.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 6. AST zero-signing / zero-real-money guard
# ---------------------------------------------------------------------------


def test_ast_zero_signing_guard_across_all_venues(tmp_path):
    banned_roots = {
        "eth_account", "web3", "py_clob_client", "cryptography", "ecdsa",
        "nacl", "requests", "httpx", "ccxt", "eth_keys", "coincurve", "boto3",
        "hyperliquid",
    }
    banned_attrs = {
        "sign_transaction", "sign_message", "sign_order", "send_transaction",
        "post_order", "create_order", "place_order", "modify_order", "Exchange",
    }
    banned_names = {"PRIVATE_KEY", "API_SECRET", "MNEMONIC", "SEED_PHRASE"}
    banned_strings = ("eth_account", "web3", "py_clob_client")
    venue_files = sorted((PROJECT_ROOT / "src" / "venues").rglob("*.py"))
    assert venue_files, "venues glob must find modules"
    live_file = PROJECT_ROOT / "src" / "venues" / "live" / "__init__.py"
    assert live_file.is_file()
    for path in venue_files:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in banned_roots, f"{root} in {path}"
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                # Relative imports (from .hyperliquid_paper ...) have
                # module=None; absolute Hyperliquid SDK imports trip here.
                if node.level == 0 and root in banned_roots:
                    raise AssertionError(f"{root} in {path}")
            elif isinstance(node, ast.Attribute):
                assert node.attr not in banned_attrs, f"{node.attr} in {path}"
                assert node.attr != "private_key", f"private_key attr in {path}"
            elif isinstance(node, ast.Name):
                assert node.id not in banned_names, f"{node.id} in {path}"
                assert node.id.lower() != "private_key", f"private_key in {path}"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                lowered = node.value.lower()
                assert "private_key" not in lowered, f"private_key string in {path}"
                for token in banned_strings:
                    assert token not in lowered, f"{token} in {path}"
        public = [n for n in dir(ast.parse(text)) ]  # keep linter honest; real check below
        assert public is not None
    # The live contract ships abstract submit/cancel stubs only: every such
    # def lives in src/venues/live/__init__.py and raises NotImplementedError.
    for path in venue_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in {"submit_order", "cancel_order"}:
                assert path == live_file, f"{node.name} in {path}"
                body = ast.dump(node)
                assert "NotImplementedError" in body, f"{node.name} in {path} is not abstract"
    # The live contract itself has no network client at all.
    live_text = live_file.read_text(encoding="utf-8")
    assert "urllib" not in live_text
    assert "requests" not in live_text
    assert "httpx" not in live_text
    # No *.db artifacts were left in the repository tree by these tests.
    assert not list(PROJECT_ROOT.glob("*.db"))


# ---------------------------------------------------------------------------
# 7. Service unit + watchdog venues wiring
# ---------------------------------------------------------------------------


def _unit_keys(path: Path, section: str) -> dict[str, str]:
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    assert parser.has_section(section), f"{path.name} missing [{section}]"
    return dict(parser.items(section))


def test_venues_service_directives():
    unit = PROJECT_ROOT / "deploy" / "financebot-venues.service"
    assert unit.is_file()
    unit_section = _unit_keys(unit, "Unit")
    assert unit_section.get("OnFailure") == "financebot-alert@%n.service"
    assert unit_section.get("StartLimitIntervalSec") == "1800"
    assert unit_section.get("StartLimitBurst") == "5"
    service = _unit_keys(unit, "Service")
    assert service.get("User") == "financebot"
    assert service.get("Group") == "financebot"
    assert service.get("WorkingDirectory") == "/opt/financebot"
    assert (service.get("EnvironmentFile") or "").startswith("/etc/financebot.env")
    assert service.get("Environment") is not None
    # Raw text: multiple Environment lines collapse in configparser.
    text = unit.read_text(encoding="utf-8")
    assert "Environment=PYTHONUNBUFFERED=1" in text
    assert "Environment=FINANCEBOT_PAPER=true" in text
    assert service.get("ExecStart") == "/opt/financebot/.venv/bin/python /opt/financebot/ops/offensive_tournament.py --loop --output-json /opt/financebot/models/tournament_scorecard.json"
    assert service.get("Restart") == "on-failure"
    assert service.get("RestartSec") == "15"
    assert service.get("NoNewPrivileges") == "true"
    assert service.get("ProtectSystem") == "full"
    assert service.get("ProtectHome") == "read-only"
    assert service.get("PrivateTmp") == "true"
    assert service.get("MemoryMax") == "1G"
    assert service.get("SyslogIdentifier") == "financebot-venues"


def test_watchdog_venues_evaluation_and_cli(capsys):
    assert watchdog.DEFAULT_VENUES_UNIT == "financebot-venues-runner.service"
    healthy = watchdog.evaluate_venues_health(
        watchdog.VenuesHealthSnapshot(now=NOW, telemetry_last=NOW - timedelta(minutes=2), service_active=True)
    )
    assert healthy.severity == "ok" and healthy.exit_code == 0
    silent = watchdog.evaluate_venues_health(
        watchdog.VenuesHealthSnapshot(now=NOW, telemetry_last=NOW - timedelta(minutes=31), service_active=True)
    )
    assert silent.severity == "critical" and silent.exit_code == 2
    assert "venues_missing_telemetry" in silent.reasons
    inactive = watchdog.evaluate_venues_health(
        watchdog.VenuesHealthSnapshot(now=NOW, telemetry_last=NOW - timedelta(minutes=2), service_active=False)
    )
    assert "venues_service_inactive" in inactive.reasons
    unknown = watchdog.evaluate_venues_health(
        watchdog.VenuesHealthSnapshot(now=NOW, telemetry_last=NOW - timedelta(minutes=2), service_active=None)
    )
    assert "venues_cannot_determine_service_state" in unknown.reasons
    blind = watchdog.evaluate_venues_health(
        watchdog.VenuesHealthSnapshot(now=NOW, telemetry_last=NOW - timedelta(minutes=2), service_active=True, journal_readable=False)
    )
    assert blind.reasons == ("venues_cannot_read_journal",)
    # CLI defaults keep single-unit behavior (venues None, healthy still ok).
    parser = watchdog.build_parser()
    args = parser.parse_args(["--once"])
    assert args.venues_unit == "financebot-venues-runner.service"
    assert args.check_venues is False
    args_on = parser.parse_args(["--once", "--check-venues", "--venues-unit", "financebot-venues.service"])
    assert args_on.check_venues is True
    # End-to-end drill with venues enabled stays critical (both silent).
    code = watchdog.main(["--once", "--simulate-silence", "31m", "--check-venues", "--models-dir", "nonexistent", "--no-alert"])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 2
    assert payload["venues"] is not None
    assert payload["venues"]["severity"] == "critical"
    # Without --check-venues the venues block is explicitly None (no drift
    # in the SPEC-W1-13 default verdict).
    code2 = watchdog.main(["--once", "--simulate-silence", "10m", "--models-dir", "nonexistent", "--no-alert"])
    payload2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code2 == 0
    assert payload2["venues"] is None
    assert payload2["reasons"] == ["healthy"]


# ---------------------------------------------------------------------------
# 8. Round-1 review regression (B1/B2/B3 fail-closed guarantees)
# ---------------------------------------------------------------------------


def test_b1_double_pm_sleeve_demotion_never_goes_negative_or_over_reserve():
    # Regression: _redistribute double-counted the remainder, producing
    # negative HL weights and reserve=1.05.
    alloc = allocate_capital(1000.0, drawdowns={"polymarket": -0.3, "kalshi": -0.3})
    assert all(v >= 0.0 for v in alloc.weights.values())
    assert alloc.weights["reserve"] <= 1.0
    assert validate_weights(alloc.weights) is True
    assert _weights_sum(alloc) == pytest.approx(1.0, abs=1e-9)


@pytest.mark.parametrize("equity", [5000.0, 30000.0])
@pytest.mark.parametrize("throttle", [0.7, 1.0, 1.2])
def test_b1_ungraduated_alpaca_double_demotion_stays_valid(equity, throttle):
    alloc = allocate_capital(
        equity,
        alpaca_graduated=False,
        drawdowns={"polymarket": -0.3, "kalshi": -0.3},
        regime_throttle=throttle,
    )
    assert all(v >= 0.0 for v in alloc.weights.values()), dict(alloc.weights)
    assert validate_weights(alloc.weights) is True


def test_b1_tight_multi_sleeve_capacity_clip_respects_caps():
    # Regression: capacity redistribution must be stable and never push a
    # capacity-clipped sleeve back above its fillable-depth cap.
    alloc = allocate_capital(3000.0, capacities={"polymarket": 30.0, "alpaca": 30.0})
    assert alloc.allocations_usd["polymarket"] <= 30.0 + 1e-6
    assert alloc.allocations_usd["alpaca"] <= 30.0 + 1e-6
    assert all(v >= 0.0 for v in alloc.weights.values())
    assert validate_weights(alloc.weights) is True


def test_b2_verify_live_arm_without_receipt_fails_closed(tmp_path):
    # Regression: graduation_receipt=None used to skip hash/verdict
    # verification and arm on a fabricated arm-file hash alone.
    arm = _write_arm(tmp_path, sha="a" * 64)
    verification = verify_live_arm(
        "1A", "polymarket",
        arm_file_path=arm,
        graduation_receipt=None,
        env=_env(),
    )
    assert verification.armed is False
    assert any("receipt" in reason for reason in verification.reasons)


def test_b3_1a_min_opps_cannot_be_lowered_below_20():
    # Regression: min_opps=0 in submitted metrics let opps=1 graduate.
    metrics = {
        "verified_opportunities": 1,
        "days_observed": 14,
        "unrecovered_leg_failures": 0,
        "fill_integrity": 0.95,
        "net_pnl_usd": 1.0,
        "min_opps": 0,
    }
    verdict = graduation_gate.evaluate_engine("1A", metrics)
    assert verdict.verdict != "GRADUATE_LIVE"
    assert verdict.verdict == "CONTINUE_PAPER"


def test_w7_07k_portfolio_bss_matches_aggregate_scores(tmp_path):
    from src.venues.scoring import ContractScore, aggregate_scores

    models = tmp_path / "models"
    models.mkdir()
    scoring_db = models / "scoring.db"
    conn = sqlite3.connect(str(scoring_db))
    conn.execute(
        "CREATE TABLE scores (market_id TEXT, model_prob REAL, market_prob_at_entry REAL, outcome INTEGER, "
        "brier_model REAL, brier_market REAL, log_loss_model REAL, log_loss_market REAL, brier_skill REAL, "
        "paper_pnl REAL, fees REAL, intel_cost REAL, resolved_at TEXT, score_version TEXT, side TEXT)"
    )
    # Extreme low-probability contract: tiny brier_market makes the stored
    # per-contract brier_skill explode, distorting a plain AVG(brier_skill).
    rows = [
        ("m1", 0.6, 0.99, 1, 0.16, 0.0001, 0.3, 0.01, -1599.0, 5.0, 0.1, 0.02, "2026-12-01T00:00:00+00:00", "v1", "YES"),
        ("m2", 0.9, 0.6, 1, 0.01, 0.16, 0.1, 0.5, 0.9375, 7.0, 0.1, 0.03, "2026-12-01T00:00:00+00:00", "v1", "YES"),
    ]
    conn.executemany("INSERT INTO scores VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()

    status = tournament.collect_ledger("scoring", scoring_db)
    assert status.status == "ok"
    extra = status.extra
    assert int(extra["scores_count"]) == 2
    assert float(extra["scores_avg_brier_model"]) == pytest.approx(0.085)
    assert float(extra["scores_avg_brier_market"]) == pytest.approx(0.08005)
    expected_bss = 1.0 - (0.085 / 0.08005)
    assert float(extra["scores_avg_brier_skill"]) == pytest.approx(expected_bss)
    # Plain average of stored per-contract skills would be ~-799, far off.
    assert float(extra["scores_avg_brier_skill"]) != pytest.approx((-1599.0 + 0.9375) / 2.0, abs=1.0)

    scores = tuple(
        ContractScore(
            market_id=row[0],
            model_prob=row[1],
            market_prob_at_entry=row[2],
            outcome=row[3],
            brier_model=row[4],
            brier_market=row[5],
            log_loss_model=row[6],
            log_loss_market=row[7],
            brier_skill=row[8],
            paper_pnl=row[9],
            fees=row[10],
            intel_cost=row[11],
            resolved_at=NOW,
        )
        for row in rows
    )
    summary = aggregate_scores(scores, bootstrap=10, seed=42)
    assert float(extra["scores_avg_brier_skill"]) == pytest.approx(summary.brier_skill)
    assert float(extra["scores_avg_brier_model"]) == pytest.approx(summary.mean_brier_model)
    assert float(extra["scores_avg_brier_market"]) == pytest.approx(summary.mean_brier_market)
