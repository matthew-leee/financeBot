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
