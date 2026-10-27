"""End-to-end tests for the offline research replay CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

import research_replay


def write_inputs(tmp_path: Path) -> tuple[Path, Path]:
    bars_path = tmp_path / "bars.csv"
    targets_path = tmp_path / "targets.csv"
    timestamps = pd.date_range("2026-01-05 00:00", periods=4, freq="h", tz="UTC")
    pd.DataFrame(
        {
            "timestamp": timestamps,
            "symbol": ["AAA"] * 4,
            "open": [100.0, 101.0, 102.0, 103.0],
            "close": [101.0, 102.0, 103.0, 104.0],
            "volume": [1_000.0] * 4,
        }
    ).to_csv(bars_path, index=False)
    pd.DataFrame({"timestamp": [timestamps[0]], "AAA": [1.0]}).to_csv(targets_path, index=False)
    return bars_path, targets_path


def run_cli(tmp_path: Path, *extra: str) -> int:
    bars_path, targets_path = write_inputs(tmp_path)
    return research_replay.main(
        [
            "--bars",
            str(bars_path),
            "--targets",
            str(targets_path),
            "--initial-cash",
            "10000",
            "--commission-bps",
            "10",
            "--slippage-bps",
            "5",
            "--periods-per-year",
            "252",
            "--output-dir",
            str(tmp_path / "out"),
            *extra,
        ]
    )


def test_cli_runs_offline_and_writes_all_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_cli(tmp_path) == 0
    captured = capsys.readouterr()
    assert "final_equity" in captured.out

    out = tmp_path / "out"
    for name in (
        "trades.csv",
        "orders.csv",
        "equity_curve.csv",
        "buy_and_hold_trades.csv",
        "buy_and_hold_equity.csv",
        "metadata.json",
    ):
        assert (out / name).exists(), name

    metadata = json.loads((out / "metadata.json").read_text())
    assert metadata["inputs"]["bars_sha256"]
    assert metadata["inputs"]["targets_sha256"]
    assert metadata["timing"]["execution"].startswith("first bar open strictly after")
    assert metadata["costs"]["commission_bps"] == 10.0
    assert metadata["costs"]["slippage_bps"] == 5.0
    assert metadata["strategy_metrics"]["total_trades"] == 1
    assert metadata["buy_and_hold_metrics"]["total_trades"] == 1
    assert metadata["all_cash_metrics"]["total_return"] == 0.0
    assert "not a replay" in metadata["scope"]


def test_cli_reports_negative_targets_and_unknown_symbols(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bars_path, targets_path = write_inputs(tmp_path)
    pd.DataFrame({"timestamp": [pd.Timestamp("2026-01-05", tz="UTC")], "AAA": [-0.5]}).to_csv(
        targets_path, index=False
    )
    exit_code = research_replay.main(
        [
            "--bars",
            str(bars_path),
            "--targets",
            str(targets_path),
            "--initial-cash",
            "10000",
            "--commission-bps",
            "0",
            "--slippage-bps",
            "0",
            "--periods-per-year",
            "252",
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    assert exit_code == 2
    assert "negative weight" in capsys.readouterr().err

    pd.DataFrame({"timestamp": [pd.Timestamp("2026-01-05", tz="UTC")], "MISSING": [1.0]}).to_csv(
        targets_path, index=False
    )
    exit_code = research_replay.main(
        [
            "--bars",
            str(bars_path),
            "--targets",
            str(targets_path),
            "--initial-cash",
            "10000",
            "--commission-bps",
            "0",
            "--slippage-bps",
            "0",
            "--periods-per-year",
            "252",
            "--output-dir",
            str(tmp_path / "out2"),
        ]
    )
    assert exit_code == 2
    assert "absent from bars" in capsys.readouterr().err


def test_cli_missing_required_columns_fails_cleanly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bars_path = tmp_path / "bars.csv"
    targets_path = tmp_path / "targets.csv"
    pd.DataFrame({"timestamp": ["2026-01-05"], "symbol": ["AAA"], "close": [1.0]}).to_csv(
        bars_path, index=False
    )
    pd.DataFrame({"timestamp": ["2026-01-05"], "AAA": [1.0]}).to_csv(targets_path, index=False)

    exit_code = research_replay.main(
        [
            "--bars",
            str(bars_path),
            "--targets",
            str(targets_path),
            "--initial-cash",
            "1000",
            "--commission-bps",
            "0",
            "--slippage-bps",
            "0",
            "--periods-per-year",
            "252",
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    assert exit_code == 2
    assert "missing columns" in capsys.readouterr().err


def main_with_costs(tmp_path: Path, *cost_flags: str, output: str = "out") -> int:
    bars_path, targets_path = write_inputs(tmp_path)
    return research_replay.main(
        [
            "--bars",
            str(bars_path),
            "--targets",
            str(targets_path),
            "--initial-cash",
            "10000",
            "--periods-per-year",
            "252",
            "--output-dir",
            str(tmp_path / output),
            *cost_flags,
        ]
    )


def test_cli_refuses_an_all_zero_cost_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """SPEC-W2-07 I1: no research run may silently assume free trading."""
    exit_code = main_with_costs(
        tmp_path,
        "--spread-bps",
        "0",
        "--commission-bps",
        "0",
        "--slippage-bps",
        "0",
    )

    assert exit_code == 2
    assert "ALL-ZERO" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_cli_allow_zero_costs_marks_evidence_invalid(tmp_path: Path) -> None:
    exit_code = main_with_costs(
        tmp_path,
        "--spread-bps",
        "0",
        "--commission-bps",
        "0",
        "--slippage-bps",
        "0",
        "--allow-zero-costs",
    )

    assert exit_code == 0
    metadata = json.loads((tmp_path / "out" / "metadata.json").read_text())
    assert metadata["evidence_valid"] is False
    assert metadata["costs"]["is_zero_cost"] is True
    assert metadata["costs"]["allow_zero_costs"] is True


def test_cli_records_every_cost_input_and_rate_guard_thresholds(tmp_path: Path) -> None:
    exit_code = main_with_costs(
        tmp_path,
        "--spread-bps",
        "7",
        "--commission-bps",
        "1",
        "--slippage-bps",
        "3",
        "--venue-fee-bps",
        "0.5",
        "--ai-cost-per-decision-usd",
        "0.25",
    )

    assert exit_code == 0
    metadata = json.loads((tmp_path / "out" / "metadata.json").read_text())
    costs = metadata["costs"]
    assert costs["spread_bps"] == 7.0
    assert costs["commission_bps"] == 1.0
    assert costs["slippage_bps"] == 3.0
    assert costs["venue_fee_bps"] == 0.5
    assert costs["ai_cost_per_decision_usd"] == 0.25
    assert costs["round_trip_bps"] > 0.0
    assert metadata["evidence_valid"] is True
    # SPEC-W2-03 I5: the thresholds in force travel with the report.
    assert metadata["rate_guard_thresholds"]
    assert "RATE_GUARD_HY_OAS_LEVEL_BPS" in metadata["rate_guard_thresholds"]


def test_cli_accepts_a_cost_model_json_document(tmp_path: Path) -> None:
    document = tmp_path / "costs.json"
    document.write_text(
        json.dumps(
            {
                "spread_bps": 6.0,
                "commission_bps": 2.0,
                "slippage_bps": 4.0,
                "venue_fee_bps": 0.0,
                "ai_cost_per_decision_usd": 0.0,
            }
        ),
        encoding="utf-8",
    )

    assert main_with_costs(tmp_path, "--cost-model", str(document)) == 0
    metadata = json.loads((tmp_path / "out" / "metadata.json").read_text())
    assert metadata["costs"]["spread_bps"] == 6.0
    assert metadata["costs"]["commission_bps"] == 2.0
    assert metadata["costs"]["slippage_bps"] == 4.0

    # Inline JSON works the same way, and an explicit flag still wins.
    inline = json.dumps(
        {"spread_bps": 9.0, "commission_bps": 0.0, "slippage_bps": 1.0}
    )
    assert (
        main_with_costs(
            tmp_path,
            "--cost-model",
            inline,
            "--spread-bps",
            "11",
            output="out-inline",
        )
        == 0
    )
    inline_meta = json.loads((tmp_path / "out-inline" / "metadata.json").read_text())
    assert inline_meta["costs"]["spread_bps"] == 11.0


def test_cli_rejects_unknown_cost_model_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = main_with_costs(
        tmp_path, "--cost-model", json.dumps({"spread_bps": 4.0, "magic_bps": 1.0})
    )

    assert exit_code == 2
    assert "unknown fields" in capsys.readouterr().err


def test_cli_does_not_import_alpaca() -> None:
    source = Path(research_replay.__file__).read_text()
    assert "import alpaca" not in source.lower()
    assert "from alpaca" not in source.lower()


def test_cli_accepts_bars_without_volume_column(tmp_path: Path) -> None:
    bars_path, targets_path = write_inputs(tmp_path)
    bars = pd.read_csv(bars_path).drop(columns=["volume"])
    bars.to_csv(bars_path, index=False)

    exit_code = research_replay.main(
        [
            "--bars",
            str(bars_path),
            "--targets",
            str(targets_path),
            "--initial-cash",
            "10000",
            "--commission-bps",
            "0",
            "--slippage-bps",
            "0",
            "--periods-per-year",
            "252",
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )

    assert exit_code == 0
