"""Smoke tests for the dual-engine training panel builder (train_dual.py)."""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from xgboost import XGBRegressor

import config
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.model_io import ModelRegistry
from src.validation import PanelWalkForwardReport, ValidationMetrics
from train_dual import build_panel

UTC = timezone.utc


def _seed_store(
    store: PointInTimeFeatureStore,
    symbols: list[str],
    days: int = 320,
    *,
    base: datetime | None = None,
) -> datetime:
    if base is None:
        base = (
            datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            - timedelta(days=days + 1)
        )
    for i in range(days):
        et = base + timedelta(days=i)
        for j, sym in enumerate(symbols):
            store.upsert_records(
                [
                    PointInTimeRecord(
                        event_time=et,
                        available_at=et,
                        source="alpaca",
                        entity_id=sym,
                        field="close",
                        value=100.0 + i * 0.2 + j * 7.0,
                    )
                ]
            )
    return base + timedelta(days=days - 1)


def test_build_panel_is_leakage_safe_and_complete(tmp_path) -> None:
    store = PointInTimeFeatureStore(str(tmp_path / "fs"))
    # Keep the universe small so the snapshot grid stays fast.
    symbols = ["AAA"]
    original_core = config.CORE_UNIVERSE
    original_hedge = config.HEDGE_UNIVERSE
    config.CORE_UNIVERSE = ("AAA",)
    config.HEDGE_UNIVERSE = ()
    try:
        last_stored = _seed_store(store, symbols)
        panel, feature_cols = build_panel(
            store, lookback_days=400, date_step_days=20, horizon=5
        )
    finally:
        config.CORE_UNIVERSE = original_core
        config.HEDGE_UNIVERSE = original_hedge

    assert not panel.empty
    for col in ("timestamp", "symbol", "fwd_return_5", "label_end_time_5"):
        assert col in panel.columns

    labels = panel.dropna(subset=["fwd_return_5"])
    assert len(labels) > 0
    # Every label's end must lie strictly beyond its decision timestamp...
    assert (labels["label_end_time_5"] > labels["timestamp"]).all()
    # ...and within stored history (no fabricated future). The bound is
    # DERIVED from the seed so it can never drift from the fixture.
    last_stored_close = pd.Timestamp(last_stored)
    assert (labels["label_end_time_5"] <= last_stored_close).all()
    assert all(c not in feature_cols for c in ("timestamp", "symbol"))


# ---------------------------------------------------------------------------
# SPEC-W1-05 / D1 + SPEC-W1-06 / D2: gate -> fit -> register, offline
# ---------------------------------------------------------------------------


def _gate_fold(
    fold_id: int, *, performance: bool = True, **overrides
) -> ValidationMetrics:
    base = dict(
        fold_id=fold_id,
        n_train=100 + fold_id,
        n_test=20,
        rank_ic=0.05,
        hit_rate=0.55,
        mean_return=0.01,
        turnover=0.3,
        max_drawdown=-0.02 if performance else None,
        net_sharpe=0.8 if performance else None,
        cost_adjusted_pnl=0.03 if performance else None,
        n_return_windows=4 if performance else 0,
        performance_status="performance" if performance else "ic_only",
    )
    base.update(overrides)
    return ValidationMetrics(**base)


def _gate_report(
    *, performance_folds: int = 2, leakage: dict | None = None
) -> PanelWalkForwardReport:
    folds = [_gate_fold(i + 1, performance=i < performance_folds) for i in range(3)]
    checks = {
        "no_train_after_test_start": True,
        "no_label_overlap": True,
        "all_symbols_split_by_time": True,
        "deterministic_after_shuffle": True,
        "embargo_covers_max_label_horizon": True,
    }
    if leakage:
        checks.update(leakage)
    return PanelWalkForwardReport(
        metrics_by_fold=folds,
        aggregate={
            "folds": float(len(folds)),
            "requested_folds": 3.0,
            "skipped_folds": 0.0,
            "mean_rank_ic": 0.05,
            "mean_hit_rate": 0.55,
            "mean_net_sharpe": 0.8 if performance_folds else None,
            "total_cost_adjusted_pnl": 0.06 if performance_folds else None,
            "worst_max_drawdown": -0.02 if performance_folds else None,
            "performance_folds": float(performance_folds),
            "ic_only_folds": float(len(folds) - performance_folds),
        },
        leakage_checks=checks,
        requested_folds=3,
    )


def _offline_panel(rows: int = 40) -> pd.DataFrame:
    stamps = pd.date_range("2024-01-01", periods=rows, freq="D", tz="UTC")
    rng = np.random.default_rng(23)
    return pd.DataFrame(
        {
            "timestamp": stamps,
            "symbol": ["AAA"] * rows,
            "feat_a": rng.normal(size=rows),
            "feat_b": rng.normal(size=rows),
            "fwd_return_5": rng.normal(scale=0.01, size=rows),
            "label_end_time_5": stamps + timedelta(days=5),
        }
    )


def _run_offline_main(monkeypatch, *, report, argv: tuple[str, ...] = ()):
    """Run train_dual.main() with an offline store/panel/report.

    Only the I/O boundaries are doubled; the gate, the real final `fit`, and the
    real registry writer all execute, so this exercises the production order.
    """
    import src.data
    import src.validation as validation_module
    import train_dual

    state = {"fits": 0}

    class _Store:
        def __init__(self, path):
            self.path = path

        def load_from_disk(self) -> int:
            return 1

    def _fast_factory():
        state["fits"] += 1
        return XGBRegressor(
            n_estimators=4, max_depth=2, learning_rate=0.1, objective="reg:squarederror"
        )

    monkeypatch.setattr(src.data, "PointInTimeFeatureStore", _Store)
    monkeypatch.setattr(
        train_dual,
        "build_panel",
        lambda *args, **kwargs: (_offline_panel(), ["feat_a", "feat_b"]),
    )
    monkeypatch.setattr(
        validation_module, "walk_forward_validate_panel", lambda **kwargs: report
    )
    monkeypatch.setattr(train_dual, "default_model_factory", _fast_factory)
    monkeypatch.setattr(sys, "argv", ["train_dual.py", *argv])
    return train_dual.main(), state


def test_main_registers_a_verified_performance_artifact(monkeypatch, capsys) -> None:
    status, state = _run_offline_main(monkeypatch, report=_gate_report())
    assert status == 0
    assert state["fits"] == 1

    registry = ModelRegistry()
    artifact = registry.artifact("expected_return")
    assert artifact.horizon == "interday"
    assert artifact.estimator_type == "regressor"
    assert artifact.objective == "reg:squarederror"
    assert artifact.validation["evidence_grade"] == "performance"
    # The stamped panel/leakage evidence is persisted, not just printed.
    assert artifact.validation["panel"]["mean_rank_ic"] == 0.05
    assert artifact.validation["leakage"]["no_label_overlap"] is True
    registry.verify(("expected_return",))

    registry_path = f"{config.MODEL_REGISTRY_DIR}/registry.json"
    with open(registry_path, encoding="utf-8") as handle:
        entry = json.load(handle)["expected_return"]
    assert entry["evidence_grade"] == "performance"
    assert entry["estimator_type"] == "regressor"
    assert entry["objective"] == "reg:squarederror"

    out = capsys.readouterr().out
    assert "evidence_grade=performance" in out
    assert "Registered expected_return artifact" in out


def test_main_aborts_nonzero_before_fit_when_gate_fails(monkeypatch, capsys) -> None:
    status, state = _run_offline_main(
        monkeypatch, report=_gate_report(leakage={"no_label_overlap": False})
    )
    assert status == 1
    # Nothing was fitted and no registry entry was written.
    assert state["fits"] == 0
    assert not os.path.exists(f"{config.MODEL_REGISTRY_DIR}/registry.json")

    captured = capsys.readouterr()
    assert "ABORT" in captured.err
    assert "no_label_overlap" in captured.err


def test_main_nan_fold_metric_aborts_nonzero(monkeypatch, capsys) -> None:
    report = _gate_report()
    report.metrics_by_fold[1] = _gate_fold(2, rank_ic=math.nan)
    status, state = _run_offline_main(monkeypatch, report=report)
    assert status == 1
    assert state["fits"] == 0
    captured = capsys.readouterr()
    assert "rank_ic" in captured.err


def test_accept_ic_only_flag_defaults_to_false(monkeypatch) -> None:
    import train_dual

    captured: dict = {}
    real_parse = train_dual.argparse.ArgumentParser.parse_args

    def _spy(self, *args, **kwargs):
        namespace = real_parse(self, *args, **kwargs)
        captured.update(vars(namespace))
        return namespace

    monkeypatch.setattr(
        train_dual.argparse.ArgumentParser, "parse_args", _spy, raising=True
    )
    monkeypatch.setattr(sys, "argv", ["train_dual.py"])
    # Store is empty -> main() returns 1 before validation, which is fine: the
    # parsed namespace is what this test asserts on.
    assert train_dual.main() == 1
    assert captured["accept_ic_only"] is False


def test_default_model_factory_is_a_squared_error_regressor() -> None:
    import train_dual

    model = train_dual.default_model_factory()
    assert isinstance(model, XGBRegressor)
    assert model.objective == "reg:squarederror"


def test_train_dual_embargo_covers_holiday_spanning_labels() -> None:
    """SPEC-W6-06: a holiday-spanning 11-day 5-bar label widens the embargo.

    The legacy ``horizon * 2 == 10d`` base cannot cover 5-bar labels that
    span US holidays (10-11+ calendar days). The resolver must widen to the
    observed max span so the real validator reports
    ``embargo_covers_max_label_horizon is True``.
    """
    import train_dual
    from src.validation import walk_forward_validate_panel

    holiday_panel = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2024-07-03", "2024-07-08", "2024-07-09"], utc=True
            ),
            "label_end_time_5": pd.to_datetime(
                ["2024-07-14", "2024-07-19", "2024-07-20"], utc=True
            ),
        }
    )
    embargo = train_dual._resolve_embargo(
        holiday_panel, label_end_col="label_end_time_5", horizon=5
    )
    assert embargo >= timedelta(days=11)
    assert embargo == timedelta(days=11)

    stamps = pd.date_range("2024-01-01", periods=200, freq="D", tz="UTC")
    rng = np.random.default_rng(7)
    panel = pd.DataFrame(
        {
            "timestamp": stamps,
            "symbol": ["AAA"] * len(stamps),
            "feat_a": rng.normal(size=len(stamps)),
            "feat_b": rng.normal(size=len(stamps)),
            "fwd_return_5": rng.normal(scale=0.01, size=len(stamps)),
            "label_end_time_5": stamps + timedelta(days=5),
        }
    )
    # Inject the July 4 holiday span: Wed 2024-07-03 -> Sun 2024-07-14 (11d).
    mask = panel["timestamp"] == pd.Timestamp("2024-07-03", tz="UTC")
    assert mask.any()
    panel.loc[mask, "label_end_time_5"] = panel.loc[mask, "timestamp"] + timedelta(
        days=11
    )
    resolved = train_dual._resolve_embargo(
        panel, label_end_col="label_end_time_5", horizon=5
    )
    assert resolved >= timedelta(days=11)
    max_span = (panel["label_end_time_5"] - panel["timestamp"]).max()
    assert resolved >= max_span.to_pytimedelta()

    def _fast_factory():
        return XGBRegressor(
            n_estimators=2, max_depth=2, learning_rate=0.1,
            objective="reg:squarederror",
        )

    report = walk_forward_validate_panel(
        panel=panel,
        feature_cols=["feat_a", "feat_b"],
        target_col="fwd_return_5",
        timestamp_col="timestamp",
        symbol_col="symbol",
        label_end_col="label_end_time_5",
        model_factory=_fast_factory,
        n_splits=2,
        min_train_period=timedelta(days=90),
        test_period=timedelta(days=20),
        embargo=resolved,
        transaction_cost_bps=0.0,
    )
    assert report.leakage_checks["embargo_covers_max_label_horizon"] is True
