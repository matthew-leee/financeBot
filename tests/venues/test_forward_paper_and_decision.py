"""SPEC-W6-04: pre-registered forward paper and pure decision gate tests.

Everything here is offline.  Ledger evidence is written to ``tmp_path`` and read
through ``AccountingLedger.open_readonly``; the decision gate is exercised as a
pure function and through its CLI.  No broker, network, or real-capital path is
touched.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import hashlib
import json
import subprocess
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from ops.deploy_gate import (
    build_parser as build_deploy_parser,
    evaluate_deploy_gate,
    main as deploy_gate_main,
)
from ops.final_decision import (
    REQUIRED_WAVES,
    VALID_VERDICTS,
    build_initial_w6_decision_record,
    build_parser as build_decision_parser,
    evaluate_final_decision,
    load_decision_record,
    main as decision_main,
    render_decision_markdown,
)
from src.accounting import AccountScope, AccountingLedger
from src.venues.forward_paper import (
    DEFAULT_KILL_EXPECTANCY_THRESHOLD_BPS,
    DEFAULT_MAX_DRAWDOWN_BUDGET_PCT,
    DEFAULT_MIN_ADDITIONAL_FILLS,
    INITIAL_W6_BASELINE_COMMIT,
    INITIAL_W6_PREREG_AT,
    INITIAL_W6_WINDOW_END,
    INITIAL_W6_WINDOW_START,
    ForwardPaperInput,
    build_initial_w6_forward_paper_report,
    create_preregistration,
    evaluate_forward_paper,
    forward_paper_report_from_dict,
    load_forward_paper_input_from_ledger,
    load_forward_paper_report,
    render_forward_paper_markdown,
    verify_forward_report_hash,
    verify_preregistration_hash,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
ALL_PASS = {wave: "PASS" for wave in REQUIRED_WAVES}
W6_PENDING = {**ALL_PASS, "W6": "PENDING"}


def _canonical_sha(payload: object) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def make_preregistration(**overrides: object):
    values = {
        "window_start": INITIAL_W6_WINDOW_START,
        "window_end": INITIAL_W6_WINDOW_END,
        "pre_registered_at": INITIAL_W6_PREREG_AT,
        "git_commit": INITIAL_W6_BASELINE_COMMIT,
        "min_additional_fills": DEFAULT_MIN_ADDITIONAL_FILLS,
        "max_drawdown_budget_pct": DEFAULT_MAX_DRAWDOWN_BUDGET_PCT,
        "kill_expectancy_threshold_bps": DEFAULT_KILL_EXPECTANCY_THRESHOLD_BPS,
    }
    values.update(overrides)
    return create_preregistration(**values)


def daily_pairs(fill_count: int, bps: float) -> tuple[tuple[str, float], ...]:
    base = date(2026, 12, 1)
    return tuple(
        ((base + timedelta(days=index)).isoformat(), float(bps))
        for index in range(fill_count)
    )


def make_forward_report(
    *,
    fill_count: int = 100,
    bps: float | tuple[tuple[str, float], ...] = 10.0,
    max_drawdown_pct: float = 0.01,
    unreconciled_count: int = 0,
    reconciliation_gaps: tuple[str, ...] = (),
    equities_alpha_pnl_usd: float = 12.5,
    sgov_carry_pnl_usd: float = 4.25,
):
    trade_bps = daily_pairs(fill_count, bps) if isinstance(bps, (int, float)) else bps
    paper_input = ForwardPaperInput(
        fill_count=fill_count,
        equities_alpha_pnl_usd=equities_alpha_pnl_usd,
        sgov_carry_pnl_usd=sgov_carry_pnl_usd,
        polymarket_paper_pnl_usd=1.5,
        hyperliquid_paper_pnl_usd=-0.75,
        daily_trade_bps=trade_bps,
        max_drawdown_pct=max_drawdown_pct,
        unreconciled_count=unreconciled_count,
        reconciliation_gaps=reconciliation_gaps,
    )
    return evaluate_forward_paper(make_preregistration(), paper_input)


def make_ablation_report(
    commit: str = INITIAL_W6_BASELINE_COMMIT, **extra: object
) -> dict:
    document: dict = {
        "schema_version": 1,
        "spec": "SPEC-W6-03",
        "git_commit": commit,
        "git_dirty": False,
        "variants": {},
        "paired_comparisons": {},
    }
    document.update(extra)
    document["reproducibility_sha256"] = _canonical_sha(document)
    return document


def make_w6_03_ablation_report(
    commit: str = INITIAL_W6_BASELINE_COMMIT,
) -> dict:
    """Mirror `final_ablation.compute_reproducibility_sha256` exactly."""
    document = make_ablation_report(commit=commit)
    document["generated_at"] = "2026-12-06T09:47:54+00:00"
    document["run_id"] = "20261206-094754"
    document["note"] = "café — deterministic fixture"
    payload = {
        str(key): value
        for key, value in document.items()
        if str(key) not in ("generated_at", "run_id", "reproducibility_sha256")
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    document["reproducibility_sha256"] = hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()
    return document


# ---------------------------------------------------------------------------
# 1. Pre-registration, fill gate, carry separation, real ledger reconciliation
# ---------------------------------------------------------------------------


def _make_ledger(path: Path, name: str = "acct-w6") -> AccountingLedger:
    return AccountingLedger(
        path,
        AccountScope("paper", name),
        Decimal("1000"),
        START,
        empty_start_confirmed=True,
    )


def test_forward_paper_preregistration_fill_gate_carry_separation_and_reconciliation(
    tmp_path: Path,
) -> None:
    preregistration = make_preregistration()
    assert preregistration.min_additional_fills == 100
    assert preregistration.max_drawdown_budget_pct == 0.08
    assert preregistration.kill_expectancy_threshold_bps == 0.0
    assert len(preregistration.pre_reg_sha256) == 64
    assert verify_preregistration_hash(preregistration) is True
    assert (
        verify_preregistration_hash(
            dataclasses.replace(preregistration, min_additional_fills=99)
        )
        is False
    )

    typed = ForwardPaperInput(
        fill_count=37,
        equities_alpha_pnl_usd=12.5,
        sgov_carry_pnl_usd=4.25,
        polymarket_paper_pnl_usd=1.5,
        hyperliquid_paper_pnl_usd=-0.75,
        daily_trade_bps=(
            ("2026-12-07", 10.0),
            ("2026-12-07", -2.0),
            ("2026-12-08", 4.0),
        ),
        max_drawdown_pct=0.02,
    )
    report = evaluate_forward_paper(preregistration, typed)
    again = evaluate_forward_paper(preregistration, typed)

    assert report.fill_count == 37
    assert report.fill_gate_passed is False
    assert report.fill_progress == "37 / 100"
    assert report.equities_alpha_pnl_usd == pytest.approx(12.5)
    assert report.sgov_carry_pnl_usd == pytest.approx(4.25)
    assert report.total_equities_and_carry_pnl_usd == pytest.approx(16.75)
    assert report.polymarket_paper_pnl_usd == pytest.approx(1.5)
    assert report.hyperliquid_paper_pnl_usd == pytest.approx(-0.75)
    assert report.net_expectancy_bps == pytest.approx(4.0)
    assert report.ci_95_low_bps is not None
    assert report.ci_95_high_bps is not None
    assert report.ci_95_low_bps <= report.ci_95_high_bps
    assert report.reconciled is True
    assert report.reconciliation_gaps == ()
    assert verify_forward_report_hash(report) is True
    assert (report.report_sha256, report.ci_95_low_bps) == (
        again.report_sha256,
        again.ci_95_low_bps,
    )
    round_trip = forward_paper_report_from_dict(
        json.loads(json.dumps(report.to_dict()))
    )
    assert verify_forward_report_hash(round_trip) is True
    assert round_trip.report_sha256 == report.report_sha256
    assert round_trip.fill_count == 37
    missing_hash = report.to_dict()
    missing_hash.pop("report_sha256")
    missing_hash_path = tmp_path / "missing-hash.json"
    missing_hash_path.write_text(json.dumps(missing_hash), encoding="utf-8")
    with pytest.raises(ValueError, match="report_sha256"):
        load_forward_paper_report(missing_hash_path)

    markdown = render_forward_paper_markdown(report)
    for expected in (
        "37 / 100",
        "$12.50",
        "$4.25",
        "$1.50",
        "-$0.75",
        "STAY_SOAK",
        INITIAL_W6_WINDOW_START,
        INITIAL_W6_WINDOW_END,
        "100",
        "0.08",
        "0.0",
        preregistration.pre_reg_sha256,
        report.report_sha256,
        "## What remains unproven",
    ):
        assert expected in markdown

    # Real ledger evidence: SGOV carry is separated from equities alpha.
    ledger_path = tmp_path / "ledger.db"
    ledger = _make_ledger(ledger_path)
    try:
        ledger.ingest_activities(
            [
                {
                    "id": "sgov-buy",
                    "type": "FILL",
                    "symbol": "SGOV",
                    "side": "buy",
                    "qty": "5",
                    "price": "100",
                    "transaction_time": "2026-01-05T15:00:00Z",
                },
                {
                    "id": "sgov-sell",
                    "type": "FILL",
                    "symbol": "SGOV",
                    "side": "sell",
                    "qty": "5",
                    "price": "101",
                    "transaction_time": "2026-01-06T15:00:00Z",
                },
                {
                    "id": "sgov-div",
                    "type": "DIV",
                    "symbol": "SGOV",
                    "amount": "2.5",
                    "transaction_time": "2026-01-07T15:00:00Z",
                },
                {
                    "id": "aapl-buy",
                    "type": "FILL",
                    "symbol": "AAPL",
                    "side": "buy",
                    "qty": "1",
                    "price": "10",
                    "transaction_time": "2026-01-08T15:00:00Z",
                },
                {
                    "id": "aapl-sell",
                    "type": "FILL",
                    "symbol": "AAPL",
                    "side": "sell",
                    "qty": "1",
                    "price": "20",
                    "transaction_time": "2026-01-09T15:00:00Z",
                },
            ]
        )
    finally:
        ledger.close()

    loaded = load_forward_paper_input_from_ledger(
        ledger_path, now=datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    assert loaded.fill_count == 2  # SGOV sweep fills are not trading fills
    assert loaded.equities_alpha_pnl_usd == pytest.approx(10.0)
    assert loaded.sgov_carry_pnl_usd == pytest.approx(7.5)
    assert loaded.unreconciled_count == 0
    assert loaded.reconciliation_gaps == ()
    assert loaded.source == "accounting_ledger_readonly"
    loaded_report = evaluate_forward_paper(preregistration, loaded)
    assert loaded_report.reconciled is True
    assert loaded_report.equities_alpha_pnl_usd == pytest.approx(10.0)
    assert loaded_report.sgov_carry_pnl_usd == pytest.approx(7.5)

    # A clean empty 0 / 100 ledger must NOT be reported as a reconciliation gap.
    empty_path = tmp_path / "empty.db"
    _make_ledger(empty_path, name="acct-empty").close()
    empty = load_forward_paper_input_from_ledger(empty_path, min_trades=100)
    assert empty.fill_count == 0
    assert empty.unreconciled_count == 0
    assert empty.reconciliation_gaps == ()
    assert evaluate_forward_paper(preregistration, empty).reconciled is True

    # Real integrity gaps are preserved verbatim and block reconciliation.
    bad_path = tmp_path / "bad.db"
    bad = _make_ledger(bad_path, name="acct-bad")
    try:
        bad.ingest_activities(
            [
                {
                    "id": "future",
                    "type": "FILL",
                    "symbol": "AAPL",
                    "side": "buy",
                    "qty": "1",
                    "price": "10",
                    "transaction_time": "2030-01-02T15:00:00Z",
                },
                {
                    "id": "split",
                    "type": "SPLIT",
                    "symbol": "AAPL",
                    "qty": "2",
                    "transaction_time": "2026-01-02T12:00:00Z",
                },
            ]
        )
    finally:
        bad.close()
    bad_input = load_forward_paper_input_from_ledger(
        bad_path, now=datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    assert "no_fills" not in bad_input.reconciliation_gaps
    assert "insufficient_fills" not in bad_input.reconciliation_gaps
    assert "future_dated_fill" in bad_input.reconciliation_gaps
    assert "unreconciled_activity:split" in bad_input.reconciliation_gaps
    assert bad_input.unreconciled_count == 1
    assert evaluate_forward_paper(preregistration, bad_input).reconciled is False


# ---------------------------------------------------------------------------
# 2. All four decision outcomes
# ---------------------------------------------------------------------------


def test_final_decision_all_four_outcomes_promote_stay_soak_kill_blocked() -> None:
    ablation = make_ablation_report()

    promote = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=10.0, max_drawdown_pct=0.01),
        ablation,
        ALL_PASS,
    )
    assert promote.verdict == "PROMOTE"
    assert promote.fill_count == 100
    assert promote.min_additional_fills == 100
    assert len(promote.decision_sha256) == 64
    assert promote.ablation_report_sha256 == ablation["reproducibility_sha256"]

    # Integrate with the real SPEC-W6-03 canonicalisation: volatile
    # generated_at/run_id are excluded and Unicode is not ASCII-escaped.
    w6_ablation = make_w6_03_ablation_report()
    w6_promote = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=10.0), w6_ablation, ALL_PASS
    )
    assert w6_promote.verdict == "PROMOTE"
    assert (
        w6_promote.ablation_report_sha256
        == w6_ablation["reproducibility_sha256"]
    )
    tampered_w6 = copy.deepcopy(w6_ablation)
    tampered_w6["note"] = "changed after hashing"
    assert (
        evaluate_final_decision(
            make_forward_report(fill_count=100, bps=10.0), tampered_w6, ALL_PASS
        ).verdict
        == "BLOCKED"
    )

    stay = evaluate_final_decision(
        make_forward_report(fill_count=50, bps=10.0), ablation, W6_PENDING
    )
    assert stay.verdict == "STAY_SOAK"
    assert any("minimum not reached" in reason for reason in stay.reasons)
    assert any("PENDING" in reason for reason in stay.reasons)

    kill = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=-5.0), ablation, ALL_PASS
    )
    assert kill.verdict == "KILL_CRITERIA"
    assert any("rebuild" in reason for reason in kill.reasons)

    zero_edge = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=0.0), ablation, ALL_PASS
    )
    assert zero_edge.verdict == "KILL_CRITERIA"

    # Enough fills with all-positive economics still cannot promote until every
    # reviewer gate is PASS.
    pending_after_fills = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=10.0), ablation, W6_PENDING
    )
    assert pending_after_fills.verdict == "BLOCKED"
    assert any("not PASS: W6" in reason for reason in pending_after_fills.reasons)

    # A fill count at/above the gate without any expectancy evidence blocks.
    no_expectancy = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=()), ablation, ALL_PASS
    )
    assert no_expectancy.verdict == "BLOCKED"
    assert any("net_expectancy_bps is None" in reason for reason in no_expectancy.reasons)

    blocked = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=10.0, max_drawdown_pct=0.5),
        ablation,
        ALL_PASS,
    )
    assert blocked.verdict == "BLOCKED"
    assert any("drawdown" in reason for reason in blocked.reasons)

    # Positive point estimate but a CI lower bound at/below zero is still soak.
    mixed = tuple(
        [("2026-12-%02d" % ((index % 28) + 1), 10.0) for index in range(51)]
        + [("2027-01-%02d" % ((index % 28) + 1), -8.0) for index in range(49)]
    )
    ci_soak = evaluate_final_decision(
        make_forward_report(fill_count=100, bps=mixed), ablation, ALL_PASS
    )
    assert ci_soak.verdict == "STAY_SOAK"
    assert ci_soak.net_expectancy_bps is not None
    assert ci_soak.net_expectancy_bps > 0.0
    assert ci_soak.ci_95_low_bps is not None
    assert ci_soak.ci_95_low_bps <= 0.0
    assert {promote.verdict, stay.verdict, kill.verdict, blocked.verdict} <= VALID_VERDICTS


# ---------------------------------------------------------------------------
# 3. Reviewer failure, reconciliation gaps, hash/commit mismatch
# ---------------------------------------------------------------------------


def test_final_decision_blocks_on_reviewer_fail_reconciliation_gap_or_hash_mismatch() -> None:
    report = make_forward_report(fill_count=100, bps=10.0, max_drawdown_pct=0.01)
    ablation = make_ablation_report()
    assert (
        evaluate_final_decision(report, ablation, ALL_PASS).verdict == "PROMOTE"
    )

    failed_gates = dict(ALL_PASS)
    failed_gates["W3"] = "FAIL"
    failed = evaluate_final_decision(report, ablation, failed_gates)
    assert failed.verdict == "BLOCKED"
    assert any("wave_reviewer_gate_FAIL:W3" in reason for reason in failed.reasons)

    for bad_gates in (
        {wave: status for wave, status in ALL_PASS.items() if wave != "W6"},
        {**ALL_PASS, "W5": "MAYBE"},
        None,
    ):
        assert (
            evaluate_final_decision(report, ablation, bad_gates).verdict == "BLOCKED"
        )

    gap_only = make_forward_report(
        fill_count=100,
        bps=10.0,
        reconciliation_gaps=("future_dated_fill",),
    )
    unreconciled = make_forward_report(
        fill_count=100,
        bps=10.0,
        unreconciled_count=1,
        reconciliation_gaps=("unreconciled_activity:split",),
    )
    for candidate in (gap_only, unreconciled):
        decision = evaluate_final_decision(candidate, ablation, ALL_PASS)
        assert decision.verdict == "BLOCKED"
        assert any("reconciliation" in reason for reason in decision.reasons)

    stale_report = dataclasses.replace(report, fill_count=99)
    assert verify_forward_report_hash(stale_report) is False
    stale = evaluate_final_decision(stale_report, ablation, ALL_PASS)
    assert stale.verdict == "BLOCKED"
    assert any("hash verification" in reason for reason in stale.reasons)

    tampered_prereg = dataclasses.replace(
        report, preregistration=dataclasses.replace(report.preregistration, min_additional_fills=99)
    )
    tampered = evaluate_final_decision(tampered_prereg, ablation, ALL_PASS)
    assert tampered.verdict == "BLOCKED"
    assert any("pre-registration hash" in reason for reason in tampered.reasons)

    tampered_ablation = copy.deepcopy(ablation)
    tampered_ablation["variants"] = {"V0": {"tampered": True}}
    assert (
        evaluate_final_decision(report, tampered_ablation, ALL_PASS).verdict
        == "BLOCKED"
    )

    assert (
        evaluate_final_decision(
            report, ablation, ALL_PASS, expected_forward_sha256="0" * 64
        ).verdict
        == "BLOCKED"
    )
    assert (
        evaluate_final_decision(
            report, ablation, ALL_PASS, expected_ablation_sha256="0" * 64
        ).verdict
        == "BLOCKED"
    )
    assert (
        evaluate_final_decision(
            report, ablation, ALL_PASS, expected_git_commit="deadbee"
        ).verdict
        == "BLOCKED"
    )

    wrong_commit_ablation = make_ablation_report(commit="abc1234")
    mismatch = evaluate_final_decision(report, wrong_commit_ablation, ALL_PASS)
    assert mismatch.verdict == "BLOCKED"
    assert any("commit mismatch" in reason for reason in mismatch.reasons)

    assert evaluate_final_decision(None, ablation, ALL_PASS).verdict == "BLOCKED"
    assert evaluate_final_decision(report, None, ALL_PASS).verdict == "BLOCKED"


# ---------------------------------------------------------------------------
# 4. No override, no real-capital path
# ---------------------------------------------------------------------------


def test_final_decision_no_override_flag_and_no_real_capital_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = make_forward_report(fill_count=100, bps=10.0)
    ablation = make_ablation_report()
    forward_path = tmp_path / "forward.json"
    ablation_path = tmp_path / "ablation.json"
    gates_path = tmp_path / "gates.json"
    forward_path.write_text(json.dumps(report.to_dict()), encoding="utf-8")
    ablation_path.write_text(json.dumps(ablation), encoding="utf-8")
    gates_path.write_text(json.dumps(ALL_PASS), encoding="utf-8")

    exit_code = decision_main(
        [
            "--forward-report",
            str(forward_path),
            "--ablation-report",
            str(ablation_path),
            "--wave-gates",
            str(gates_path),
            "--force",
        ]
    )
    assert exit_code == 2
    assert "forbidden" in capsys.readouterr().err

    parser = build_decision_parser()
    options = set(parser._option_string_actions)
    assert "--force" in options  # accepted only so it can be refused
    assert "--override" not in options
    assert "--force" not in parser.format_help()
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(
            [
                "--forward-report",
                "f.json",
                "--ablation-report",
                "a.json",
                "--wave-gates",
                "g.json",
                "--override",
                "yes",
            ]
        )
    assert excinfo.value.code == 2

    real_capital = evaluate_final_decision(
        report, ablation, ALL_PASS, real_capital_path_detected=True
    )
    assert real_capital.verdict == "BLOCKED"
    assert any("real_capital_path_detected" in reason for reason in real_capital.reasons)

    forbidden = [
        "PRIVATE_KEY",
        "API_SECRET",
        "SIGNATURE",
        "eth_account",
        "web3",
        "py_clob_client",
        "submit_order",
        "post_order",
        "Exchange(",
    ]
    forbidden_import_fragments = (
        "alpaca",
        "requests",
        "httpx",
        "urllib",
        "socket",
        "web3",
        "eth_account",
        "py_clob_client",
    )
    for relative in ("src/venues/forward_paper.py", "ops/final_decision.py"):
        path = PROJECT_ROOT / relative
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{token} leaked into {relative}"
        tree = ast.parse(text, filename=relative)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not any(
                        fragment in alias.name for fragment in forbidden_import_fragments
                    ), (relative, alias.name)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not any(
                    fragment in module for fragment in forbidden_import_fragments
                ), (relative, module)
            elif isinstance(node, ast.Attribute):
                assert node.attr not in {"submit_order", "post_order"}
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"submit_order", "post_order"}
    assert "urllib.request" not in (
        PROJECT_ROOT / "src/venues/forward_paper.py"
    ).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. Deploy gate integration (additive decision record)
# ---------------------------------------------------------------------------


DEPLOY_COMMIT = "a" * 40


def make_deploy_report(*, with_reproducibility: bool = False) -> dict:
    report: dict = {
        "schema_version": 1,
        "spec": "SPEC-W2-08",
        "git_commit": DEPLOY_COMMIT,
        "git_dirty": False,
        "evidence_valid": True,
        "window_consistent": True,
        "symbols_consistent": True,
        "cost_model_shared": True,
        "symbols": ["AAPL", "SPY", "BTC/USD"],
        "cost_inputs": {
            "spread_bps": 4.0,
            "commission_bps": 0.0,
            "slippage_bps": 2.0,
            "venue_fee_bps": 0.0,
            "ai_cost_per_decision_usd": 0.0,
            "is_zero_cost": False,
            "evidence_valid": True,
        },
        "variants": {
            variant: {
                "status": "ok",
                "metrics": {
                    "trade_count": 150,
                    "sufficient_evidence": True,
                    "evidence_valid": True,
                },
            }
            for variant in ("V0", "V1", "V2")
        },
        "paired_comparisons": {
            "V1_vs_V0": {
                "available": True,
                "paired_delta_bps": 5.0,
                "ci_95_low": 1.0,
                "ci_95_high": 9.0,
                "significant": True,
            },
            "V2_vs_V1": {
                "available": True,
                "paired_delta_bps": 8.0,
                "ci_95_low": 2.0,
                "ci_95_high": 14.0,
                "significant": True,
            },
        },
        "sufficient_evidence": True,
    }
    if with_reproducibility:
        report["reproducibility_sha256"] = _canonical_sha(report)
    return report


def decision_document(
    *,
    verdict: str = "PROMOTE",
    commit: str = DEPLOY_COMMIT,
    ablation_sha256: str = "b" * 64,
) -> dict:
    return {
        "verdict": verdict,
        "git_commit": commit,
        "ablation_report_sha256": ablation_sha256,
        "forward_report_sha256": "f" * 64,
        "pre_reg_sha256": "e" * 64,
        "decision_sha256": "d" * 64,
        "fill_count": 0,
        "min_additional_fills": 100,
        "wave_reviewer_gates": dict(ALL_PASS),
        "reasons": ["synthetic decision record for SPEC-W6-04"],
    }


def write_decision_json(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def write_decision_markdown(path: Path, document: dict) -> Path:
    block = json.dumps(document, sort_keys=True, separators=(",", ":"))
    path.write_text(
        "# decision\n\n<!-- final-decision-record-json\n" + block + "\n-->\n",
        encoding="utf-8",
    )
    return path


def _clean_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    commands = (
        ("init",),
        ("config", "user.email", "gate@example.invalid"),
        ("config", "user.name", "Deploy Gate"),
    )
    for args in commands:
        result = subprocess.run(
            ["git", *args],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0 and args[0] != "init":
            pytest.skip(f"git unavailable: {result.stderr.strip()}")
    (path / "README.md").write_text("clean\n", encoding="utf-8")
    for args in (("add", "README.md"), ("commit", "-m", "initial")):
        result = subprocess.run(
            ["git", *args],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            pytest.skip(f"git {args} failed: {result.stderr.strip()}")
    return path


def test_deploy_gate_rejects_mismatched_or_kill_decision_record(tmp_path: Path) -> None:
    candidate = tmp_path / "ablation.json"
    candidate.write_text(json.dumps(make_deploy_report()), encoding="utf-8")
    file_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()

    matching = write_decision_json(
        tmp_path / "decision.json",
        decision_document(ablation_sha256=file_hash),
    )
    allowed, reasons = evaluate_deploy_gate(
        candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=matching,
    )
    assert allowed is True, reasons
    assert reasons == ()

    stay_record = write_decision_json(
        tmp_path / "decision-stay.json",
        decision_document(verdict="STAY_SOAK", ablation_sha256=file_hash),
    )
    allowed, reasons = evaluate_deploy_gate(
        candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=stay_record,
    )
    assert allowed is True, reasons

    markdown = write_decision_markdown(
        tmp_path / "decision.md",
        decision_document(ablation_sha256=file_hash),
    )
    allowed, reasons = evaluate_deploy_gate(
        candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=markdown,
    )
    assert allowed is True, reasons

    for verdict in ("KILL_CRITERIA", "BLOCKED", "SOMETHING_ELSE"):
        record = write_decision_json(
            tmp_path / f"decision-{verdict}.json",
            decision_document(verdict=verdict, ablation_sha256=file_hash),
        )
        allowed, reasons = evaluate_deploy_gate(
            candidate,
            expected_commit=DEPLOY_COMMIT,
            allow_dirty=True,
            decision_record_path=record,
        )
        assert allowed is False, verdict
        assert any("decision_record_verdict" in reason for reason in reasons), reasons

    commit_mismatch = write_decision_json(
        tmp_path / "commit-mismatch.json",
        decision_document(commit="c" * 40, ablation_sha256=file_hash),
    )
    allowed, reasons = evaluate_deploy_gate(
        candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=commit_mismatch,
    )
    assert allowed is False
    assert any("decision_record_commit_mismatch" in reason for reason in reasons)

    hash_mismatch = write_decision_json(
        tmp_path / "hash-mismatch.json",
        decision_document(ablation_sha256="0" * 64),
    )
    allowed, reasons = evaluate_deploy_gate(
        candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=hash_mismatch,
    )
    assert allowed is False
    assert any("decision_record_ablation_sha256" in reason for reason in reasons)

    missing = tmp_path / "does-not-exist.json"
    allowed, reasons = evaluate_deploy_gate(
        candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=missing,
    )
    assert allowed is False
    assert any("decision_record_unreadable" in reason for reason in reasons)

    malformed = tmp_path / "malformed.md"
    malformed.write_text("# no embedded record\n", encoding="utf-8")
    allowed, reasons = evaluate_deploy_gate(
        candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=malformed,
    )
    assert allowed is False
    assert any("decision_record_unreadable" in reason for reason in reasons)

    # A candidate that carries its own reproducibility hash can be matched by
    # that hash instead of the raw file bytes.
    repro_candidate = tmp_path / "repro.json"
    repro_report = make_deploy_report(with_reproducibility=True)
    repro_candidate.write_text(json.dumps(repro_report), encoding="utf-8")
    repro_hash = repro_report["reproducibility_sha256"]
    repro_decision = write_decision_json(
        tmp_path / "repro-decision.json",
        decision_document(ablation_sha256=repro_hash),
    )
    allowed, reasons = evaluate_deploy_gate(
        repro_candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=repro_decision,
    )
    assert allowed is True, reasons

    # End-to-end: a decision record produced by the pure gate (not hand-built)
    # must be accepted by the deploy gate for the same candidate.
    auto_forward = evaluate_forward_paper(
        make_preregistration(git_commit=DEPLOY_COMMIT),
        ForwardPaperInput(
            fill_count=100,
            equities_alpha_pnl_usd=12.5,
            sgov_carry_pnl_usd=4.25,
            daily_trade_bps=daily_pairs(100, 10.0),
            max_drawdown_pct=0.01,
        ),
    )
    auto_record = evaluate_final_decision(auto_forward, repro_report, ALL_PASS)
    assert auto_record.verdict == "PROMOTE"
    auto_path = write_decision_json(
        tmp_path / "auto-decision.json", auto_record.to_dict()
    )
    allowed, reasons = evaluate_deploy_gate(
        repro_candidate,
        expected_commit=DEPLOY_COMMIT,
        allow_dirty=True,
        decision_record_path=auto_path,
    )
    assert allowed is True, reasons

    parser = build_deploy_parser()
    assert "--decision-record" in parser._option_string_actions

    clean_repo = _clean_git_repo(tmp_path / "clean-repo")
    cli_args = [
        "--report",
        str(candidate),
        "--expected-commit",
        DEPLOY_COMMIT,
        "--repo-root",
        str(clean_repo),
    ]
    assert (
        deploy_gate_main([*cli_args, "--decision-record", str(matching)]) == 0
    )
    kill_record = tmp_path / "decision-KILL_CRITERIA.json"
    assert (
        deploy_gate_main([*cli_args, "--decision-record", str(kill_record)]) == 1
    )


# ---------------------------------------------------------------------------
# 6. Committed honest artifacts
# ---------------------------------------------------------------------------


def test_committed_w6_artifacts_match_honest_stay_soak_recomputation() -> None:
    forward_path = PROJECT_ROOT / "artifacts/research/W6-forward-paper.md"
    decision_path = PROJECT_ROOT / "artifacts/research/W6-decision.md"
    assert forward_path.is_file(), "W6-forward-paper.md is missing"
    assert decision_path.is_file(), "W6-decision.md is missing"

    forward_report = build_initial_w6_forward_paper_report()
    decision_record = build_initial_w6_decision_record()

    assert forward_path.read_text(encoding="utf-8") == render_forward_paper_markdown(
        forward_report
    )
    assert decision_path.read_text(encoding="utf-8") == render_decision_markdown(
        decision_record
    )

    forward_text = forward_path.read_text(encoding="utf-8")
    decision_text = decision_path.read_text(encoding="utf-8")
    assert "0 / 100" in forward_text
    assert "STAY_SOAK" in forward_text
    assert "$0.00" in forward_text
    assert "0 / 100" in decision_text
    assert "STAY_SOAK" in decision_text

    assert forward_report.fill_count == 0
    assert forward_report.fill_progress == "0 / 100"
    assert forward_report.equities_alpha_pnl_usd == 0.0
    assert forward_report.sgov_carry_pnl_usd == 0.0
    assert forward_report.polymarket_paper_pnl_usd == 0.0
    assert forward_report.hyperliquid_paper_pnl_usd == 0.0
    assert forward_report.net_expectancy_bps is None
    assert forward_report.ci_95_low_bps is None
    assert forward_report.reconciled is True
    assert forward_report.preregistration.git_commit == INITIAL_W6_BASELINE_COMMIT

    assert decision_record.verdict == "STAY_SOAK"
    assert decision_record.fill_count == 0
    assert decision_record.min_additional_fills == 100
    assert decision_record.wave_reviewer_gates == {
        "W1": "PASS",
        "W2": "PASS",
        "W3": "PASS",
        "W4": "PASS",
        "W5": "PASS",
        "W6": "PENDING",
    }
    assert decision_record.git_commit == INITIAL_W6_BASELINE_COMMIT
    assert decision_record.forward_report_sha256 == forward_report.report_sha256
    assert decision_record.pre_reg_sha256 == forward_report.preregistration.pre_reg_sha256

    document = load_decision_record(decision_path)
    assert document["verdict"] == "STAY_SOAK"
    assert document["fill_count"] == 0
    assert document["min_additional_fills"] == 100
    assert document["decision_sha256"] == decision_record.decision_sha256
    assert document["forward_report_sha256"] == forward_report.report_sha256
    assert document["wave_reviewer_gates"]["W6"] == "PENDING"

    # Nothing in this repository may ship a ledger database.
    assert not [
        path
        for path in PROJECT_ROOT.rglob("*.db")
        if ".git" not in path.parts
    ]
