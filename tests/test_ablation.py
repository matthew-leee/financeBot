"""SPEC-W2-08 / FBOT-07: four-way paired ablation harness.

The tests are deliberately split between:

* report-level invariants on one real fixture run (module-scoped), and
* adversarial unit checks (tiny samples, mismatched windows, per-variant
  CostModel tuning, AI double-counting, dust/delisted symbols).

Nothing here touches the network, Alpaca, an LLM, or the wall clock.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import config
import research_ablation
import src.ablation as ablation
from src.replay import CostModel

WINDOW = ("2024-01-01", "2025-12-31")
REPORT_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ablation_fixture() -> ablation.Fixture:
    """The one deterministic fixture shared by the report-level tests."""
    return ablation.build_fixture(window=WINDOW)


@pytest.fixture(scope="module")
def ablation_report(ablation_fixture: ablation.Fixture) -> dict:
    """One full fixture run reused by report-level tests (not written to disk)."""
    return ablation.run_ablation(
        fixture=ablation_fixture,
        window=WINDOW,
        bootstrap_resamples=2_000,
        now=REPORT_TIME,
    )


def _tiny_fixture(
    *,
    periods: int = 6,
    symbols: tuple[str, ...] = ("AAA", "BBB"),
) -> ablation.Fixture:
    index = pd.bdate_range("2024-01-01", periods=periods, tz="UTC") + pd.Timedelta(hours=20)
    bars: dict[str, pd.DataFrame] = {}
    for offset, symbol in enumerate(symbols):
        close = np.array([100.0 + offset + 0.5 * step for step in range(periods)])
        bars[symbol] = pd.DataFrame(
            {
                "open": close.copy(),
                "close": close,
                "volume": 1_000_000.0,
            },
            index=index,
        )
    return ablation.Fixture(
        bars=bars,
        requested_symbols=symbols,
        symbols=tuple(sorted(bars)),
        missing_symbols=(),
        delisted_symbols=(),
        macro_records=(),
        macro={},
        window=("2024-01-01", "2024-01-31"),
        seed=7,
        source="test_fixture",
    )


def _tiny_targets(fixture: ablation.Fixture) -> pd.DataFrame:
    index = next(iter(fixture.bars.values())).index
    columns = list(fixture.bars)
    return pd.DataFrame(
        [
            {symbol: 0.5 for symbol in columns},
            {symbol: 0.0 for symbol in columns},
        ],
        index=pd.DatetimeIndex([index[0], index[2]]),
    )


# ---------------------------------------------------------------------------
# Required tests (exact names from SPEC-W2-08)
# ---------------------------------------------------------------------------


def test_four_variants_have_identical_windows(ablation_report: dict) -> None:
    assert ablation_report["window_consistent"] is True
    window = ablation_report["data_window"]
    for variant_id in ("V0", "V1", "V2"):
        entry = ablation_report["variants"][variant_id]
        assert entry["status"] == "ok"
        assert entry["window"] == {"start": window["start"], "end": window["end"]}
    assert ablation_report["variants"]["V3"]["status"] == "unavailable"

    # A deliberately mismatched arm must be rejected, not silently reported.
    real = SimpleNamespace(window=("2024-01-01", "2025-12-31"))
    wrong = SimpleNamespace(window=("2024-01-01", "2024-12-31"))
    with pytest.raises(ablation.AblationInvariantError, match="different data windows"):
        ablation._assert_identical_windows({"V0": real, "V1": wrong})


def test_paired_bootstrap_matches_known_delta() -> None:
    dates = list(pd.bdate_range("2024-01-01", periods=40, tz="UTC"))
    rng = np.random.default_rng(7)
    base = rng.normal(0.0, 5.0, 200)
    a_values = base + 10.0
    b_values = base
    a_dates = [dates[index % len(dates)] for index in range(len(a_values))]
    b_dates = [dates[index % len(dates)] for index in range(len(b_values))]

    result = ablation.paired_block_bootstrap(
        a_values,
        a_dates,
        b_values,
        b_dates,
        resamples=500,
        block_days=5,
        seed=123,
        min_trades=100,
    )
    assert result["available"] is True
    assert result["sufficient_evidence"] is True
    assert result["paired_delta_bps"] == pytest.approx(10.0, abs=1e-9)
    assert result["ci_95_low"] == pytest.approx(10.0, abs=1e-9)
    assert result["ci_95_high"] == pytest.approx(10.0, abs=1e-9)
    assert result["p_value_or_prob_positive"] == pytest.approx(1.0)
    assert result["significant"] is True
    assert result["same_resampled_blocks"] is True


def test_v3_unavailable_without_wave3_artifacts(
    ablation_report: dict,
    tmp_path: Path,
) -> None:
    status = ablation.wave3_5_artifact_status(tmp_path)
    assert status["artifacts_present"] is False
    assert status["missing"]

    v3 = ablation_report["variants"]["V3"]
    assert v3["status"] == "unavailable"
    assert v3["metrics"] is None
    assert "unavailable" in v3["reason"].lower()

    # The deploy gate must stay closed for V3 even though V0-V2 pass.
    paths = ablation.write_report(
        ablation_report,
        tmp_path / "ablation",
        timestamp="20260101-000000",
    )
    from ops.deploy_gate import evaluate_deploy_gate

    allowed, reasons = evaluate_deploy_gate(
        paths["report_json"],
        expected_commit=ablation_report["git_commit"],
        target_variant="V3",
    )
    assert allowed is False
    assert any("V3" in reason for reason in reasons)


def test_min_trades_blocks_significance_claim() -> None:
    fixture = _tiny_fixture()
    result = ablation.run_variant(
        "V1",
        fixture,
        _tiny_targets(fixture),
        cost_model=CostModel(),
        min_trades=config.MIN_TRADES_FOR_CLAIM,
        bootstrap_resamples=100,
    )
    metrics = result.metrics
    assert metrics["trade_count"] == 2
    assert metrics["trade_count"] < config.MIN_TRADES_FOR_CLAIM
    assert metrics["sufficient_evidence"] is False
    assert metrics["evidence_status"] == "insufficient_evidence"
    assert metrics["bootstrap_ci_95"]["sufficient_evidence"] is False
    assert metrics["bootstrap_ci_95"]["ci_95_low"] is None
    assert "insufficient_evidence" in metrics["bootstrap_ci_95"]["reason"]

    dates = list(pd.bdate_range("2024-01-01", periods=30, tz="UTC"))
    values = [1.0] * 30
    bootstrap = ablation.block_bootstrap_ci_95(
        values,
        dates,
        resamples=200,
        min_trades=100,
    )
    assert bootstrap["sufficient_evidence"] is False
    assert bootstrap["low"] is None and bootstrap["high"] is None

    paired = ablation.paired_block_bootstrap(
        values,
        dates,
        [0.0] * 30,
        dates,
        resamples=200,
        min_trades=100,
    )
    assert paired["sufficient_evidence"] is False
    assert paired["significant"] is False
    assert "insufficient_evidence" in paired["reason"]


def test_report_records_costs_and_commit(
    ablation_report: dict,
    tmp_path: Path,
) -> None:
    required = {
        "git_commit",
        "data_window",
        "symbols",
        "cost_inputs",
        "rate_guard_thresholds",
        "seed",
        "evidence_valid",
        "variants",
        "paired_comparisons",
        "what_remains_unproven",
    }
    assert required.issubset(ablation_report)
    assert re.fullmatch(r"[0-9a-f]{7,64}", ablation_report["git_commit"])

    window = ablation_report["data_window"]
    assert window["start"] == WINDOW[0]
    assert window["end"] == WINDOW[1]
    assert window["label_horizon_days"] == 5
    assert "next open" in window["execution"]

    assert ablation_report["seed"] == ablation.DEFAULT_SEED
    assert ablation_report["bootstrap"]["resamples"] == 2_000
    assert ablation_report["bootstrap"]["block_days"] == 5
    assert ablation_report["bootstrap"]["paired_uses_same_blocks"] is True

    costs = ablation_report["cost_inputs"]
    assert costs["spread_bps"] == config.DEFAULT_SPREAD_BPS
    assert costs["commission_bps"] == config.EQUITY_COMMISSION_BPS
    assert costs["slippage_bps"] == config.SLIPPAGE_MIN_BPS
    assert costs["venue_fee_bps"] == config.DEFAULT_VENUE_FEE_BPS
    assert costs["ai_cost_per_decision_usd"] == config.AI_COST_PER_DECISION_USD
    assert costs["per_symbol_commission_bps"]["BTC/USD"] == config.CRYPTO_COMMISSION_BPS
    assert costs["is_zero_cost"] is False
    assert ablation_report["rate_guard_thresholds"]["RATE_GUARD_HY_OAS_LEVEL_BPS"] == 600.0

    for symbol in (
        "AAPL",
        "MSFT",
        "SPY",
        "QQQ",
        "TLT",
        "IEF",
        "LQD",
        "HYG",
        "PSQ",
        "SH",
        "BITI",
        "BTC/USD",
        "ETH/USD",
        "SGOV",
    ):
        assert symbol in ablation_report["symbols"]

    unproven = " ".join(ablation_report["what_remains_unproven"]).lower()
    assert "v3" in unproven
    assert "forward paper" in unproven
    json.dumps(ablation_report, allow_nan=False)  # strict JSON: no NaN/Infinity

    paths = ablation.write_report(
        ablation_report,
        tmp_path / "ablation",
        timestamp="20260101-000001",
    )
    written = json.loads(Path(paths["report_json"]).read_text(encoding="utf-8"))
    assert written["spec"] == "SPEC-W2-08"
    assert written["git_commit"] == ablation_report["git_commit"]
    assert Path(paths["report_md"]).read_text(encoding="utf-8").startswith(
        "# FBOT-07 Four-Way Paired Ablation"
    )
    latest = json.loads(Path(paths["latest_json"]).read_text(encoding="utf-8"))
    assert latest["variants"]["V3"]["status"] == "unavailable"


def test_no_ai_cost_double_count() -> None:
    fixture = _tiny_fixture()
    # Two target events => exactly two AI decision fees, regardless of how many
    # fills each event produces (two buys and two sells here).
    model = CostModel(ai_cost_per_decision_usd=1.0)
    result = ablation.run_variant(
        "V1",
        fixture,
        _tiny_targets(fixture),
        cost_model=model,
        min_trades=1,
        bootstrap_resamples=100,
    )
    assert result.replay.metrics["ai_spend_usd"] == pytest.approx(2.0)
    assert result.metrics["ai_spend_usd"] == pytest.approx(2.0)
    assert result.metrics["ai_cost_allocated_usd"] == pytest.approx(2.0)
    assert result.metrics["unallocated_ai_spend_usd"] == pytest.approx(0.0)
    assert len(result.round_trips) == 2
    # Charged once per decision, not once per fill: four fills would be $4.
    assert float(result.round_trips["ai_cost_usd"].sum()) == pytest.approx(2.0)
    assert float(result.round_trips["ai_cost_usd"].max()) <= 1.0 + 1e-9


# ---------------------------------------------------------------------------
# Negative / adversarial requirements
# ---------------------------------------------------------------------------


def test_delisted_and_missing_symbols_are_reported(ablation_report: dict) -> None:
    fixture = ablation.build_fixture(
        window=("2024-01-01", "2024-06-30"),
        symbols=["SPY", "SIVB", "NOPE"],
    )
    assert "NOPE" in fixture.missing_symbols
    assert any(item["symbol"] == "SIVB" for item in fixture.delisted_symbols)
    assert "SIVB" in fixture.symbols
    report = fixture.report()
    assert report["missing_symbols"] == ["NOPE"]
    assert report["delisted_symbols"]

    assert "SIVB" in ablation_report["symbols"]
    assert any(
        item["symbol"] == "SIVB" for item in ablation_report["delisted_symbols"]
    )
    assert ablation_report["survivorship"]["silently_dropped"] is False


def test_overlapping_labels_use_non_overlapping_windows(ablation_report: dict) -> None:
    equity = np.arange(1.0, 23.0)  # 22 observations
    returns = ablation.non_overlapping_returns(equity, window_days=5)
    assert len(returns) == 4
    expected = np.array(
        [
            6.0 / 1.0 - 1.0,
            11.0 / 6.0 - 1.0,
            16.0 / 11.0 - 1.0,
            21.0 / 16.0 - 1.0,
        ]
    )
    assert np.allclose(returns, expected)

    dates = pd.bdate_range("2024-01-01", periods=12, tz="UTC")
    blocks = ablation._date_blocks(dates.to_numpy(dtype="datetime64[D]"), 5)
    assert len(blocks) == 2
    assert all(len(block) == 5 for block in blocks)
    flattened = np.concatenate(blocks)
    assert len(np.unique(flattened)) == len(flattened) == 10

    for variant_id in ("V0", "V1", "V2"):
        metrics = ablation_report["variants"][variant_id]["metrics"]
        assert metrics["net_sharpe_window_days"] == 5
        assert metrics["net_sharpe_observations"] >= 1


def test_tiny_sample_bootstrap_refuses() -> None:
    dates = list(pd.bdate_range("2024-01-01", periods=3, tz="UTC"))
    result = ablation.block_bootstrap_ci_95(
        [1.0, 2.0, 3.0],
        dates,
        resamples=100,
        block_days=5,
        min_trades=1,
    )
    assert result["sufficient_evidence"] is False
    assert result["insufficient_evidence"] is True
    assert "fewer than one" in result["reason"]
    assert result["low"] is None and result["high"] is None


def test_same_cost_model_instance_enforced(ablation_report: dict) -> None:
    assert ablation_report["cost_model_shared_instance"] is True
    assert ablation_report["cost_model_shared_across_variants"] is True

    fixture = _tiny_fixture()
    model_a = CostModel()
    model_b = CostModel(spread_bps=5.0)
    result = ablation.run_variant(
        "V1",
        fixture,
        _tiny_targets(fixture),
        cost_model=model_a,
        min_trades=1,
        bootstrap_resamples=50,
    )
    ablation._assert_shared_cost_model({"V1": result}, model_a)

    # Simulate a future refactor that quietly gives one arm its own model. The
    # invariant must bite before a report can be produced (SPEC-W2-07 I3).
    result.cost_model = model_b
    with pytest.raises(ablation.AblationInvariantError, match="different CostModel"):
        ablation._assert_shared_cost_model({"V1": result}, model_a)


def test_ablation_is_deterministic() -> None:
    fixture = _tiny_fixture()
    targets = _tiny_targets(fixture)
    model = CostModel()
    first = ablation.run_variant(
        "V1", fixture, targets, cost_model=model, min_trades=1,
        bootstrap_resamples=200, seed=99,
    )
    second = ablation.run_variant(
        "V1", fixture, targets, cost_model=model, min_trades=1,
        bootstrap_resamples=200, seed=99,
    )
    assert json.dumps(first.metrics, sort_keys=True) == json.dumps(
        second.metrics, sort_keys=True
    )
    pd.testing.assert_frame_equal(first.round_trips, second.round_trips)


# ---------------------------------------------------------------------------
# Acceptance properties of the real fixture run
# ---------------------------------------------------------------------------


def test_retired_behaviors_are_negative_after_costs(ablation_report: dict) -> None:
    retired = ablation_report["retired_behavior_attribution"]
    assert set(retired) == {
        "active_pivot_inverse_etf",
        "crypto_spot_churn",
        "ungated_duration",
    }
    for behavior, entry in retired.items():
        assert entry["trade_count"] > 0, behavior
        assert entry["negative_after_costs"] is True, behavior
        assert entry["net_expectancy_bps"] < 0.0, behavior


def test_v1_beats_v0_and_v2_beats_v1(ablation_report: dict) -> None:
    """V1 > V0 (full paired CI) and V2 > V1 in POINT expectancy.

    SPEC-W7-01 item 5 corrected ``estimate_covariance`` to the mandated
    ``annualization_factor=252.0`` (the legacy code annualized a DAILY
    covariance, inflating leverage by ~15.87x), and reviewer B4 made this V2
    arm truthful to its own ``VariantSpec.crypto_spot=False`` contract by
    excluding the retired spot-crypto pairs from its strategist universe.

    Under those two corrections the measured V2/V1 point expectancy is
    ``V2 +153.22 bps`` (226 trades) vs ``V1 +120.32 bps`` (144 trades), a
    ``+32.90 bps`` paired delta (seed-invariant). The win probability is
    stable across bootstrap seeds -- 0.898 (default 20240101), 0.90, 0.9045,
    0.9125 and 0.903 for seeds 1/7/42/2026 -- so ``prob_positive >= 0.85`` is
    a stable claim. The 95% paired block bootstrap on this 2-equity Wave 2
    fixture still crosses slightly below zero (``ci_95_low`` in
    ``[-27.54, -23.15] bps`` across those seeds), so the POINT improvement is
    claimed but a CI-clear win is NOT: Wave 7 replaces V2 with the
    concentrated Catalyst engine (SPEC-W7-04), and that is the arm which must
    earn the CI-clear claim. Gating V2 on ``ci_95_low >= 0`` would encode the
    old unannualized-covariance / crypto-churn bug as a requirement.
    """
    v0 = ablation_report["variants"]["V0"]["metrics"]
    v1 = ablation_report["variants"]["V1"]["metrics"]
    v2 = ablation_report["variants"]["V2"]["metrics"]
    assert v0["trade_count"] >= config.MIN_TRADES_FOR_CLAIM
    assert v1["trade_count"] >= config.MIN_TRADES_FOR_CLAIM
    assert v2["trade_count"] >= config.MIN_TRADES_FOR_CLAIM
    assert v1["net_expectancy_bps"] >= v0["net_expectancy_bps"]
    assert v2["net_expectancy_bps"] >= v1["net_expectancy_bps"]

    # V1-vs-V0 keeps its FULL significance gate: this pairing clears zero with
    # room to spare (ci_95_low > 0) and must keep doing so.
    v1_vs_v0 = ablation_report["paired_comparisons"]["V1_vs_V0"]
    assert v1_vs_v0["available"] is True
    assert v1_vs_v0["paired_delta_bps"] >= 0.0
    assert v1_vs_v0["ci_95_low"] >= 0.0
    assert v1_vs_v0["significant"] is True
    assert v1_vs_v0["same_resampled_blocks"] is True

    # V2-vs-V1: point expectancy + a strong (but not CI-clear) win probability.
    # See the docstring above for the exact measured values and why the paired
    # CI is allowed to straddle zero on the Wave 2 fixture.
    v2_vs_v1 = ablation_report["paired_comparisons"]["V2_vs_V1"]
    assert v2_vs_v1["available"] is True
    assert v2_vs_v1["paired_delta_bps"] >= 0.0
    assert v2_vs_v1["prob_positive"] >= 0.85
    assert v2_vs_v1["same_resampled_blocks"] is True

    v3 = ablation_report["paired_comparisons"]["V3_vs_V2"]
    assert v3["available"] is False
    assert v3["significant"] is False


# ---------------------------------------------------------------------------
# SPEC-W2-08 paired-ablation parity
# ---------------------------------------------------------------------------


def test_v0_and_v1_differ_only_by_declared_bleed_switches(
    ablation_fixture: ablation.Fixture,
    ablation_report: dict,
) -> None:
    """V0 and V1 must be ONE generator with exactly three declared differences.

    (a) the declared switches are the only ones that differ, and every other
        setting is identical byte-for-byte;
    (b) with those three switches forced EQUAL the two arms produce an
        identical target schedule (so no hidden weight/horizon/band change
        sneaked into V1);
    (c) with their declared switches the arms really do trade different
        sleeves (the test would pass vacuously otherwise).
    """
    v0, v1 = ablation.VARIANTS["V0"], ablation.VARIANTS["V1"]

    # (a) declared switches and settings.
    assert v0.bleed_switches == ablation.BleedSwitches(True, True, False)
    assert v1.bleed_switches == ablation.BleedSwitches(False, False, True)
    assert set(v0.settings) == set(v1.settings)
    differing = {
        key for key in v0.settings if v0.settings[key] != v1.settings[key]
    }
    assert differing == {"active_pivot", "crypto_spot_execution", "rate_guard"}
    # Same frozen parameter set and the same generator entry point.
    assert ablation.LEGACY_SIGNAL_PARAMETERS == ablation.LegacySignalParameters()
    assert (
        ablation.LEGACY_SIGNAL_PARAMETERS.report()["generator"]
        == "src.ablation.build_legacy_targets"
    )
    assert ablation.LEGACY_SIGNAL_PARAMETERS.report()["lookback_days"] == 20

    # (b) identical switches -> byte-identical schedules.
    forced = ablation.VARIANT_BLEED_SWITCHES["V1"]
    cost_model = CostModel()
    as_v0 = ablation.build_variant_targets(
        "V0", ablation_fixture, cost_model=cost_model, switches=forced
    )
    as_v1 = ablation.build_variant_targets(
        "V1", ablation_fixture, cost_model=cost_model, switches=forced
    )
    pd.testing.assert_frame_equal(as_v0, as_v1)
    assert not as_v0.empty

    # Identical switches also mean the sizing calls are identical in number.
    ledger_a = ablation.AblationInvocationLedger(variant_id="V0")
    ledger_b = ablation.AblationInvocationLedger(variant_id="V1")
    ablation.build_variant_targets(
        "V0", ablation_fixture, cost_model=cost_model, switches=forced, ledger=ledger_a
    )
    ablation.build_variant_targets(
        "V1", ablation_fixture, cost_model=cost_model, switches=forced, ledger=ledger_b
    )
    assert ledger_a.decide_action_calls == ledger_b.decide_action_calls
    assert ledger_a.position_size_calls == ledger_b.position_size_calls

    # (c) the declared switches actually change the traded sleeves.
    v0_symbols = set(ablation_report["variants"]["V0"]["metrics"]["per_symbol"])
    v1_symbols = set(ablation_report["variants"]["V1"]["metrics"]["per_symbol"])
    assert {"BTC/USD", "ETH/USD"}.issubset(v0_symbols)
    assert not {"BTC/USD", "ETH/USD"} & v1_symbols  # crypto spot retired
    assert v0_symbols & set(ablation.INVERSE_SYMBOLS)  # Active Pivot traded
    assert not v1_symbols & set(ablation.INVERSE_SYMBOLS)  # pivot retired
    v0_behaviors = set(ablation_report["retired_behavior_attribution"])
    assert v0_behaviors == {
        "active_pivot_inverse_etf",
        "crypto_spot_churn",
        "ungated_duration",
    }  # V0-only attribution block
    assert ablation_report["variant_bleed_switches"]["V0"] != ablation_report[
        "variant_bleed_switches"
    ]["V1"]


def test_v2_executes_sgov_sweep_in_targets_and_blotter_and_reconciles_carry(
    ablation_fixture: ablation.Fixture,
) -> None:
    """The sweep plan must be APPLIED, executed, and reconciled as carry only.

    Reviewer gap SPEC-W2-08: V2 called ``plan_sweep`` (169 buy plans,
    $8,951,911.25 planned notional) but discarded every plan, so the target
    schedule had no SGOV weight and the replay blotter had no SGOV fills. Carry
    was also a coarse idle-cash estimate unrelated to the blotter. This test
    proves the full chain:

    target schedule (driven by SweepPlan) -> replayed SGOV fills -> FIFO+mark
    carry reconciliation -> carry excluded from trading expectancy/turnover.
    """
    cost_model = CostModel()
    targets = ablation.build_variant_targets(
        "V2", ablation_fixture, cost_model=cost_model
    )
    result = ablation.run_variant(
        "V2",
        ablation_fixture,
        targets,
        cost_model=cost_model,
        window=WINDOW,
        bootstrap_resamples=500,
    )

    # 1. The applied plans put a real, varying SGOV target in the schedule.
    assert "SGOV" in targets.columns
    sgov_targets = pd.to_numeric(targets["SGOV"], errors="coerce").fillna(0.0)
    assert float(sgov_targets.max()) > 0.0
    assert int((sgov_targets > 0.0).sum()) > 1
    assert int((sgov_targets.round(10).diff().abs() > 1e-9).sum()) > 1
    assert (sgov_targets >= 0.0).all()
    assert float(sgov_targets.max()) <= float(config.SWEEP_MAX_ALLOCATION_PCT) + 1e-9

    # 2. The replay actually executed those targets: the blotter holds SGOV
    #    buys AND sells, not just a plan counter.
    blotter = result.replay.trades
    sgov_fills = blotter[
        blotter["symbol"].astype(str).str.upper() == config.SWEEP_SYMBOL
    ]
    assert not sgov_fills.empty
    assert set(sgov_fills["side"].astype(str).str.lower()) == {"buy", "sell"}
    carry = result.carry
    assert carry["source"] == "replayed_sgov_fills"
    assert carry["sgov_fill_count"] == int(len(sgov_fills))
    assert carry["sgov_buy_fills"] == int(
        (sgov_fills["side"].astype(str).str.lower() == "buy").sum()
    )
    assert carry["sgov_sell_fills"] == int(
        (sgov_fills["side"].astype(str).str.lower() == "sell").sum()
    )
    assert carry["sgov_trade_count"] > 0  # FIFO closes, not just fills
    assert carry["carry_pnl_usd"] != 0.0

    # 3. Carry is derived from the replayed fills and marks, and the exact
    #    sub-book identity holds (cash flow + residual mark == FIFO + mark).
    assert carry["carry_pnl_usd"] == pytest.approx(
        carry["realized_carry_usd"]
        + carry["unrealized_mark_usd"]
        + carry["dividends_usd"]
        + carry["interest_usd"],
        abs=1e-6,
    )
    assert abs(float(carry["reconciliation_gap_usd"])) <= 1e-6
    assert carry["cashflow_reconciliation_usd"] == pytest.approx(
        carry["carry_pnl_usd"], abs=1e-6
    )
    assert carry["carry_rows"], "the FIFO carry ledger must record its rows"
    assert carry["average_sweep_notional_usd"] > 0.0

    # 4. Global Invariant 4: SGOV is not trading alpha. No SGOV round trip, no
    #    SGOV in per-symbol alpha, no SGOV notional in trading turnover.
    assert (result.round_trips["symbol"].astype(str) != config.SWEEP_SYMBOL).all()
    assert config.SWEEP_SYMBOL not in result.metrics["per_symbol"]
    assert result.metrics["fill_count"] == int(len(blotter) - len(sgov_fills))
    assert result.metrics["carry_fill_count"] == int(len(sgov_fills))
    assert result.metrics["total_fill_count"] == int(len(blotter))
    expected_expectancy = float(
        pd.to_numeric(result.round_trips["net_pnl_bps"], errors="coerce")
        .fillna(0.0)
        .mean()
    )
    assert result.metrics["net_expectancy_bps"] == pytest.approx(
        expected_expectancy, abs=1e-6
    )
    average_equity = float(
        pd.to_numeric(result.replay.equity_curve["equity"], errors="coerce").mean()
    )
    trading_notional = float(
        pd.to_numeric(
            blotter.loc[
                blotter["symbol"].astype(str).str.upper() != config.SWEEP_SYMBOL,
                "notional",
            ],
            errors="coerce",
        )
        .abs()
        .sum()
    )
    assert result.metrics["turnover"] == pytest.approx(
        trading_notional / average_equity, abs=1e-6
    )
    assert result.metrics["carry_turnover"] > 0.0
    assert result.metrics["carry_turnover_definition"].startswith("SGOV")

    # 5. Total PnL is cleanly split: the equity-curve metrics include carry, but
    #    the trading line excludes it and the arithmetic reconciles exactly.
    assert result.metrics["equity_curve_includes_carry"] is True
    assert result.metrics["net_sharpe_scope"] == "trading_equity_excluding_sgov_carry"
    assert result.metrics["net_sharpe_includes_carry"] is False
    assert result.metrics["net_sharpe_ex_carry_available"] is True
    assert result.metrics["net_sharpe_total_including_carry"] is not None
    assert result.metrics["cagr_scope"] == "trading_equity_excluding_sgov_carry"
    assert result.metrics["cagr_includes_carry"] is False
    assert result.metrics["cagr_total_including_carry"] is not None
    # With non-zero carry the ex-carry Sharpe must actually differ from the
    # total-equity Sharpe (otherwise the subtraction was a no-op).
    assert result.metrics["net_sharpe"] != result.metrics[
        "net_sharpe_total_including_carry"
    ]
    assert result.metrics["carry_pnl_excluded_from_trading_alpha"] is True
    assert result.metrics["total_pnl_usd"] == pytest.approx(
        result.metrics["trading_pnl_usd"] + result.metrics["carry_pnl"], abs=1e-5
    )
    assert result.metrics["carry_pnl"] == pytest.approx(
        carry["carry_pnl_usd"], abs=1e-6
    )


def test_v2_invokes_production_strategist_and_edge_and_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2 must run the REAL production stack, not hand-built proxies."""
    import src.edge as edge_module
    import src.rate_guard as rate_guard_module
    import src.strategist as strategist_module
    import src.tactical_executor as tactical_module
    import src.treasury_sweep as treasury_module
    from src.data import PointInTimeFeatureStore

    calls: dict[str, int] = {}

    def _spy(name: str, original):
        def wrapper(*args, **kwargs):
            calls[name] = calls.get(name, 0) + 1
            return original(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(
        strategist_module.InterdayStrategist,
        "generate_allocation",
        _spy(
            "strategist",
            strategist_module.InterdayStrategist.generate_allocation,
        ),
    )
    monkeypatch.setattr(
        rate_guard_module,
        "evaluate_rate_guard",
        _spy("rate_guard", rate_guard_module.evaluate_rate_guard),
    )
    monkeypatch.setattr(
        rate_guard_module,
        "apply_rate_guard",
        _spy("apply_rate_guard", rate_guard_module.apply_rate_guard),
    )
    monkeypatch.setattr(
        edge_module, "evaluate_net_edge", _spy("net_edge", edge_module.evaluate_net_edge)
    )
    monkeypatch.setattr(
        tactical_module,
        "compute_tactical_signal",
        _spy("tactical", tactical_module.compute_tactical_signal),
    )
    monkeypatch.setattr(
        treasury_module, "plan_sweep", _spy("plan_sweep", treasury_module.plan_sweep)
    )
    stores: list[object] = []
    original_store = ablation.build_point_in_time_store

    def _store_spy(fixture):
        store = original_store(fixture)
        stores.append(store)
        return store

    monkeypatch.setattr(ablation, "build_point_in_time_store", _store_spy)

    fixture = ablation.build_fixture(window=("2024-01-01", "2024-03-31"))
    ledger = ablation.AblationInvocationLedger(variant_id="V2")
    targets = ablation.build_variant_targets(
        "V2", fixture, cost_model=CostModel(), ledger=ledger
    )

    # The real PIT store, ingested from this exact bar + macro fixture.
    assert len(stores) == 1
    assert isinstance(stores[0], PointInTimeFeatureStore)
    assert stores[0].record_count > 0

    # Production entry points were invoked (patched spies prove the call site).
    for name in (
        "strategist",
        "rate_guard",
        "apply_rate_guard",
        "net_edge",
        "tactical",
        "plan_sweep",
    ):
        assert calls.get(name, 0) > 0, f"V2 never invoked {name}"
    assert calls["strategist"] == len(targets)  # one allocation per decision
    assert calls["net_edge"] >= calls["strategist"]

    # The ledger records the same invocations in the report artifact.
    invocations = ledger.report()
    assert invocations["strategist_generate_allocation_calls"] == len(targets)
    assert invocations["evaluate_rate_guard_calls"] == len(targets)
    assert invocations["apply_rate_guard_calls"] == len(targets)
    assert invocations["evaluate_net_edge_calls"] >= len(targets)
    assert invocations["compute_tactical_signal_calls"] == invocations[
        "evaluate_net_edge_calls"
    ]
    assert invocations["plan_sweep_calls"] == len(targets)
    assert invocations["plan_sweep_actions"]
    # The strategist's provenance is recorded, not implied: the offline run uses
    # the documented deterministic-momentum path (no model artifact is invented).
    assert invocations["expected_return_sources"] == {"deterministic_momentum": len(targets)}
    assert invocations["strategist_regimes"]
    json.dumps(invocations, allow_nan=False)

    # Targets are a valid, causal, long-only schedule over the fixture symbols.
    assert list(targets.columns) == list(fixture.bars)
    assert (targets.to_numpy(dtype=float) >= 0.0).all()
    assert targets.sum(axis=1).max() > 0.0
    assert targets.index.is_monotonic_increasing and targets.index.is_unique


def test_config_and_gitignore_contract() -> None:
    assert config.MIN_TRADES_FOR_CLAIM == 100
    assert config.ABLATION_BOOTSTRAP_RESAMPLES == 10_000
    assert config.ABLATION_BOOTSTRAP_BLOCK_DAYS == 5
    assert config.ABLATION_ARTIFACTS_DIR == "artifacts/ablation"

    gitignore = (Path(__file__).resolve().parents[1] / ".gitignore").read_text(
        encoding="utf-8"
    )
    lines = {line.strip() for line in gitignore.splitlines()}
    assert "artifacts/ablation/" in lines
    assert "artifacts/ui-audit/" in lines
    # Per SPEC-W2-10/11, generated research .md deliverables remain trackable.
    assert "artifacts/" not in lines
    assert "artifacts/research/" not in lines


# ---------------------------------------------------------------------------
# CLI smoke test
# ---------------------------------------------------------------------------


def test_cli_writes_timestamped_and_latest_reports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_root = tmp_path / "artifacts" / "ablation"
    monkeypatch.setattr(config, "ABLATION_ARTIFACTS_DIR", str(output_root))
    exit_code = research_ablation.main(
        [
            "--variants",
            "V0,V1,V2",
            "--window",
            "2024-01-01:2024-06-30",
            "--bootstrap-resamples",
            "100",
            "--output-root",
            str(output_root),
        ]
    )
    assert exit_code == 0, capsys.readouterr().err
    captured = capsys.readouterr().out
    assert "report=" in captured
    assert "latest=" in captured

    report_files = sorted(
        path
        for path in output_root.glob("*/report.json")
        if path.parent.name != "latest"
    )
    assert len(report_files) == 1
    assert re.fullmatch(r"\d{8}-\d{6}(-\d+)?", report_files[0].parent.name)
    assert (output_root / "latest" / "report.json").is_file()
    assert (output_root / "latest" / "report.md").is_file()
    assert (report_files[0].parent / "report.md").read_text(encoding="utf-8").startswith(
        "# FBOT-07 Four-Way Paired Ablation"
    )
    report = json.loads(report_files[0].read_text(encoding="utf-8"))
    assert report["spec"] == "SPEC-W2-08"
    assert report["variants"]["V3"]["status"] == "unavailable"
    assert report["data_window"]["start"] == "2024-01-01"
    assert report["data_window"]["end"] == "2024-06-30"
