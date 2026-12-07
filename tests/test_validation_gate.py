"""SPEC-W1-05 / D1: the mandatory validation gate before fit/registration.

``walk_forward_validate_panel`` only measures. These tests pin the decision
layer: a report with too few folds, a failed/missing leakage check, a non-finite
metric, or no cost-adjusted performance evidence must never reach ``final.fit``
or ``save_registry_artifact`` -- and an IC-only artifact may only be registered
when the operator asked for it explicitly (twice: gate flag + save flag).
"""

from __future__ import annotations

import dataclasses
import json
import math
import sys
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest
from xgboost import XGBRegressor

from src.model_io import ModelArtifactError, ModelRegistry, save_registry_artifact
from src.validation import (
    PanelWalkForwardReport,
    ValidationGateError,
    ValidationMetrics,
    assert_validation_gate,
)

LEAKAGE_KEYS = (
    "no_train_after_test_start",
    "no_label_overlap",
    "all_symbols_split_by_time",
    "deterministic_after_shuffle",
    "embargo_covers_max_label_horizon",
)

_REAL_SAVE_REGISTRY_ARTIFACT = save_registry_artifact

REQUIRED_LEAKAGE_KEYS = (
    "no_train_after_test_start",
    "no_label_overlap",
    "all_symbols_split_by_time",
    "embargo_covers_max_label_horizon",
)


# ---------------------------------------------------------------------------
# Report fixtures
# ---------------------------------------------------------------------------


def _fold(fold_id: int = 1, *, performance: bool = True, **overrides) -> ValidationMetrics:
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


def _report(
    *,
    folds: int = 3,
    performance_folds: int = 2,
    leakage: dict | None = None,
    aggregate: dict | None = None,
    metrics_by_fold: list[ValidationMetrics] | None = None,
) -> PanelWalkForwardReport:
    if metrics_by_fold is None:
        metrics_by_fold = [
            _fold(index + 1, performance=index < performance_folds)
            for index in range(folds)
        ]
    agg: dict[str, float | None] = {
        "folds": float(len(metrics_by_fold)),
        "requested_folds": 4.0,
        "skipped_folds": float(max(4 - len(metrics_by_fold), 0)),
        "mean_rank_ic": 0.05,
        "mean_hit_rate": 0.55,
        # SPEC-W7-04 G8 requires positive out-of-sample mean return evidence.
        "mean_return": 0.01,
        "mean_net_sharpe": 0.8 if performance_folds else None,
        "total_cost_adjusted_pnl": 0.06 if performance_folds else None,
        "worst_max_drawdown": -0.02 if performance_folds else None,
        "performance_folds": float(performance_folds),
        "ic_only_folds": float(max(len(metrics_by_fold) - performance_folds, 0)),
    }
    if aggregate:
        agg.update(aggregate)
    checks = {key: True for key in LEAKAGE_KEYS}
    if leakage:
        checks.update(leakage)
    return PanelWalkForwardReport(
        metrics_by_fold=metrics_by_fold,
        aggregate=agg,
        leakage_checks=checks,
        requested_folds=4,
        skipped_folds=max(4 - len(metrics_by_fold), 0),
    )


def _tiny_regressor() -> XGBRegressor:
    return XGBRegressor(
        n_estimators=4, max_depth=2, learning_rate=0.1, objective="reg:squarederror"
    )


def _trained_regressor(rows: int = 40) -> tuple[XGBRegressor, pd.DataFrame]:
    rng = np.random.default_rng(11)
    features = pd.DataFrame(
        {"feat_a": rng.normal(size=rows), "feat_b": rng.normal(size=rows)}
    )
    target = 0.01 * features["feat_a"] - 0.02 * features["feat_b"]
    model = _tiny_regressor()
    model.fit(features, target)
    return model, features


# ---------------------------------------------------------------------------
# End-to-end train_dual harness (offline, fully monkeypatched)
# ---------------------------------------------------------------------------


def _training_panel(rows: int = 40) -> pd.DataFrame:
    stamps = pd.date_range("2024-01-01", periods=rows, freq="D", tz="UTC")
    rng = np.random.default_rng(5)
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


def _install_train_dual_doubles(
    monkeypatch,
    *,
    report: PanelWalkForwardReport,
    intercept_save: bool,
    argv: tuple[str, ...] = (),
):
    """Wire train_dual.main() to an offline store/panel/report.

    Returns (train_dual_module, state) where ``state['fits']`` counts model
    constructions and ``state['saved']`` records intercepted registry writes.
    """
    import src.data
    import src.model_io
    import src.validation as validation_module
    import train_dual

    state: dict = {"fits": 0, "saved": []}

    class _Store:
        def __init__(self, path):
            self.path = path

        def load_from_disk(self) -> int:
            return 1

    def _fast_factory():
        state["fits"] += 1
        return _tiny_regressor()

    def _record_save(*args, **kwargs):
        state["saved"].append((args, kwargs))
        return "<intercepted>"

    monkeypatch.setattr(src.data, "PointInTimeFeatureStore", _Store)
    monkeypatch.setattr(
        train_dual,
        "build_panel",
        lambda *args, **kwargs: (_training_panel(), ["feat_a", "feat_b"]),
    )
    monkeypatch.setattr(
        validation_module,
        "walk_forward_validate_panel",
        lambda **kwargs: report,
    )
    monkeypatch.setattr(train_dual, "default_model_factory", _fast_factory)
    # Always (re)install the writer explicitly: monkeypatch keeps earlier
    # replacements alive for the whole test, so "do not intercept" must restore
    # the real function rather than merely skip a setattr.
    monkeypatch.setattr(
        src.model_io,
        "save_registry_artifact",
        _record_save if intercept_save else _REAL_SAVE_REGISTRY_ARTIFACT,
    )
    monkeypatch.setattr(sys, "argv", ["train_dual.py", *argv])
    return train_dual, state


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_good_report_passes_and_registers(tmp_path) -> None:
    report = _report(folds=3, performance_folds=2)
    gate = assert_validation_gate(report)
    assert gate.passed is True
    assert gate.evidence_grade == "performance"
    assert gate.problems == ()
    assert gate.checks["min_folds"] is True
    assert gate.checks["leakage_checks_all_true"] is True
    assert gate.checks["cost_adjusted_performance_evidence"] is True

    model, features = _trained_regressor()
    path = save_registry_artifact(
        "expected_return",
        model,
        feature_columns=tuple(features.columns),
        registry_dir=str(tmp_path),
        validation={
            "panel": report.aggregate,
            "leakage": report.leakage_checks,
            "evidence_grade": gate.evidence_grade,
        },
    )
    assert path == str(tmp_path / "expected_return.json")

    registry = ModelRegistry(registry_dir=str(tmp_path))
    artifact = registry.artifact("expected_return")
    assert artifact.estimator_type == "regressor"
    assert artifact.objective == "reg:squarederror"
    assert artifact.validation["evidence_grade"] == "performance"
    registry.verify(("expected_return",))

    entry = json.loads((tmp_path / "registry.json").read_text(encoding="utf-8"))[
        "expected_return"
    ]
    assert entry["evidence_grade"] == "performance"
    assert entry["estimator_type"] == "regressor"

    predictions = registry.predict("expected_return", features)
    assert np.isfinite(predictions.to_numpy()).all()
    # A regressor must not be clipped to hard {0, 1} labels.
    assert not set(np.unique(predictions.to_numpy())) <= {0.0, 1.0}


def test_train_dual_registers_performance_evidence(monkeypatch, capsys) -> None:
    report = _report(folds=3, performance_folds=2)
    train_dual, state = _install_train_dual_doubles(
        monkeypatch, report=report, intercept_save=False
    )
    assert train_dual.main() == 0
    assert state["fits"] == 1

    registry = ModelRegistry()
    artifact = registry.artifact("expected_return")
    assert artifact.validation["evidence_grade"] == "performance"
    assert artifact.horizon == "interday"
    out = capsys.readouterr().out
    assert "evidence_grade=performance" in out


# ---------------------------------------------------------------------------
# G1 / G2 / G3 -- folds and leakage evidence
# ---------------------------------------------------------------------------


def test_zero_folds_blocks_registration(monkeypatch, capsys) -> None:
    zero_fold_report = _report(folds=0, performance_folds=0)

    # The gate itself refuses the report...
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(zero_fold_report)
    assert "only 0 valid folds" in str(exc.value)

    # ...and train_dual never fits nor writes an artifact.
    train_dual, state = _install_train_dual_doubles(
        monkeypatch, report=zero_fold_report, intercept_save=True
    )
    assert train_dual.main() == 1
    assert state["saved"] == []
    assert state["fits"] == 0
    captured = capsys.readouterr()
    assert "ABORT" in captured.err
    assert "valid folds" in captured.err


@pytest.mark.parametrize("failed_key", LEAKAGE_KEYS)
def test_failed_leakage_check_blocks_registration(monkeypatch, failed_key) -> None:
    report = _report(leakage={failed_key: False})

    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(report)
    assert failed_key in str(exc.value)

    train_dual, state = _install_train_dual_doubles(
        monkeypatch, report=report, intercept_save=True
    )
    assert train_dual.main() == 1
    assert state["saved"] == []
    assert state["fits"] == 0


def test_missing_leakage_key_blocks_registration() -> None:
    """No defaults: every decisive key must be present in the report."""
    report = _report()
    for key in REQUIRED_LEAKAGE_KEYS:
        leakage = dict(report.leakage_checks)
        leakage.pop(key)
        broken = PanelWalkForwardReport(
            metrics_by_fold=list(report.metrics_by_fold),
            aggregate=dict(report.aggregate),
            leakage_checks=leakage,
        )
        with pytest.raises(ValidationGateError) as exc:
            assert_validation_gate(broken)
        assert key in str(exc.value)
        assert "missing" in str(exc.value)


def test_leakage_checks_truthy_strings_are_not_accepted() -> None:
    """A truthy ``"True"`` is not evidence: the check must be literally True."""
    report = _report(leakage={"no_label_overlap": "True"})
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(report)
    assert "no_label_overlap" in str(exc.value)

    report_truthy_one = _report(leakage={"no_label_overlap": 1})
    with pytest.raises(ValidationGateError):
        assert_validation_gate(report_truthy_one)


def test_empty_leakage_checks_block_registration() -> None:
    report = _report()
    empty = PanelWalkForwardReport(
        metrics_by_fold=list(report.metrics_by_fold),
        aggregate=dict(report.aggregate),
        leakage_checks={},
    )
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(empty)
    assert "leakage_checks is empty" in str(exc.value)


def test_inconsistent_report_counts_folds_from_list_not_aggregate() -> None:
    """aggregate['folds']=5 with an empty fold list must still fail G1."""
    report = _report(
        metrics_by_fold=[],
        aggregate={"folds": 5.0, "requested_folds": 5.0, "skipped_folds": 0.0},
    )
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(report)
    assert "only 0 valid folds" in str(exc.value)
    # The inflated aggregate is visible but does not rescue the fold count.
    assert report.aggregate["folds"] == 5.0


# ---------------------------------------------------------------------------
# G4 / G5 / G6 -- IC evidence and finiteness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_key", ["mean_rank_ic", "mean_hit_rate"])
def test_missing_ic_evidence_blocks_registration(missing_key) -> None:
    report = _report(aggregate={missing_key: None})
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(report)
    assert "IC evidence" in str(exc.value)


@pytest.mark.parametrize(
    ("bad_value", "label"),
    [(math.nan, "nan"), (math.inf, "inf"), (-math.inf, "-inf")],
)
def test_nan_aggregate_blocks_registration(bad_value, label) -> None:
    report = _report(aggregate={"mean_rank_ic": bad_value})
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(report)
    assert "mean_rank_ic" in str(exc.value)
    assert label.replace("-", "") in str(exc.value)


def test_non_numeric_aggregate_metric_blocks_registration() -> None:
    """A string/boolean metric is a type bug, not evidence."""
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(_report(aggregate={"mean_net_sharpe": "0.8"}))
    assert "mean_net_sharpe" in str(exc.value)

    with pytest.raises(ValidationGateError):
        assert_validation_gate(_report(aggregate={"performance_folds": True}))


@pytest.mark.parametrize("bad_count", [math.inf, -math.inf, math.nan])
def test_non_finite_performance_folds_raises_gate_error(bad_count) -> None:
    """G7 must fail closed, not crash with OverflowError.

    ``int(float('inf'))`` raises OverflowError, which used to escape
    ``assert_validation_gate`` entirely (an uncaught crash instead of a
    ValidationGateError). A non-finite fold count is not evidence, so the gate
    reports it and names the field.
    """
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(_report(aggregate={"performance_folds": bad_count}))
    assert "performance_folds" in str(exc.value)


# Every numeric ``ValidationMetrics`` field: the four sample/ratio metrics used
# to be the only ones checked, so a NaN ``n_train``/``n_test``/``n_return_windows``
# (which denies that anything was scored, and denies the performance evidence G7
# relies on) slipped straight through the gate.
NON_FINITE_USER_FOLD_FIELDS: tuple[str, ...] = (
    "n_train",
    "n_test",
    "rank_ic",
    "hit_rate",
    "mean_return",
    "turnover",
    "max_drawdown",
    "net_sharpe",
    "cost_adjusted_pnl",
    "n_return_windows",
)


@pytest.mark.parametrize(
    "bad_value",
    [math.nan, math.inf, -math.inf],
    ids=["nan", "pos_inf", "neg_inf"],
)
@pytest.mark.parametrize("field_name", NON_FINITE_USER_FOLD_FIELDS)
def test_nan_fold_metric_blocks_registration(field_name, bad_value) -> None:
    """G6: every numeric fold field is gated for NaN AND +/-inf."""
    folds = [_fold(1), _fold(2, **{field_name: bad_value}), _fold(3)]
    report = _report(folds=3, performance_folds=2, metrics_by_fold=folds)
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(report)
    message = str(exc.value)
    assert "fold 2" in message
    assert f"'{field_name}'" in message


@pytest.mark.parametrize("field_name", ["n_train", "n_test", "n_return_windows"])
@pytest.mark.parametrize("bad_count", [-1, -25], ids=["minus_one", "minus_25"])
def test_negative_fold_counts_block_registration(field_name, bad_count) -> None:
    """A negative sample count is not evidence; G6 names the field."""
    folds = [_fold(1), _fold(2, **{field_name: bad_count}), _fold(3)]
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(_report(folds=3, metrics_by_fold=folds))
    message = str(exc.value)
    assert f"'{field_name}'" in message
    assert "negative" in message


@pytest.mark.parametrize("field_name", ["n_train", "n_test", "n_return_windows"])
def test_boolean_fold_counts_block_registration(field_name) -> None:
    """``n_train=True`` is one training row only to a truthiness bug."""
    folds = [_fold(1), _fold(2, **{field_name: True}), _fold(3)]
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(_report(folds=3, metrics_by_fold=folds))
    message = str(exc.value)
    assert f"'{field_name}'" in message
    assert "bool" in message


def test_every_numeric_validation_metric_field_is_gated_dynamically() -> None:
    """Defense-in-depth: the gate probes the dataclass, not a frozen list.

    A new numeric ``ValidationMetrics`` field must not silently escape G6, so
    this walks the dataclass itself (independent of the parametrization above)
    and requires NaN to be blocked for each numeric field.
    """
    numeric_fields = [
        field.name
        for field in dataclasses.fields(ValidationMetrics)
        if field.name not in ("fold_id", "performance_status")
    ]
    assert set(NON_FINITE_USER_FOLD_FIELDS) <= set(numeric_fields)
    for field_name in numeric_fields:
        folds = [_fold(1), _fold(2, **{field_name: math.nan}), _fold(3)]
        with pytest.raises(ValidationGateError) as exc:
            assert_validation_gate(_report(folds=3, metrics_by_fold=folds))
        assert f"'{field_name}'" in str(exc.value)


def test_none_fold_metrics_are_tolerated_but_infinite_are_not() -> None:
    # ``None`` means "not computed" (overlapping-label panel): allowed.
    uncomputed = _fold(
        3, max_drawdown=None, net_sharpe=None, cost_adjusted_pnl=None
    )
    assert_validation_gate(
        _report(folds=3, metrics_by_fold=[_fold(1), _fold(2), uncomputed])
    ).passed
    # ``inf`` means "computed but meaningless": blocked, naming the field.
    folds = [_fold(1), _fold(2), _fold(3, net_sharpe=math.inf)]
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(_report(folds=3, metrics_by_fold=folds))
    assert "net_sharpe" in str(exc.value)


# ---------------------------------------------------------------------------
# G7 -- cost-adjusted performance evidence
# ---------------------------------------------------------------------------


def test_ic_only_requires_explicit_flag() -> None:
    report = _report(folds=3, performance_folds=0)

    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(report)
    assert "no cost-adjusted performance evidence" in str(exc.value)

    accepted = assert_validation_gate(report, accept_ic_only=True)
    assert accepted.passed is True
    assert accepted.evidence_grade == "ic_only"
    assert accepted.checks["cost_adjusted_performance_evidence"] is False
    assert accepted.checks["ic_only_accepted"] is True


def test_accept_ic_only_does_not_bypass_leakage_or_finiteness() -> None:
    """The IC-only opt-in relaxes G7 only -- never leakage or NaN checks."""
    leaky = _report(folds=3, performance_folds=0, leakage={"no_label_overlap": False})
    with pytest.raises(ValidationGateError) as exc:
        assert_validation_gate(leaky, accept_ic_only=True)
    assert "no_label_overlap" in str(exc.value)

    nan_ic = _report(folds=3, performance_folds=0, aggregate={"mean_rank_ic": math.nan})
    with pytest.raises(ValidationGateError):
        assert_validation_gate(nan_ic, accept_ic_only=True)


def test_save_registry_artifact_rejects_ic_only(tmp_path) -> None:
    model, features = _trained_regressor()
    with pytest.raises(ModelArtifactError) as exc:
        save_registry_artifact(
            "expected_return",
            model,
            feature_columns=tuple(features.columns),
            registry_dir=str(tmp_path),
            validation={"evidence_grade": "ic_only"},
        )
    assert "cost-adjusted performance evidence" in str(exc.value)
    # Nothing was written: no half-registered artifact.
    assert not (tmp_path / "registry.json").exists()

    # Missing evidence_grade defaults to the stricter ic_only grade.
    with pytest.raises(ModelArtifactError):
        save_registry_artifact(
            "expected_return",
            model,
            feature_columns=tuple(features.columns),
            registry_dir=str(tmp_path),
            validation={"panel": {}, "leakage": {}},
        )


def test_save_registry_artifact_allow_ic_only_is_explicit(tmp_path) -> None:
    model, features = _trained_regressor()
    save_registry_artifact(
        "expected_return",
        model,
        feature_columns=tuple(features.columns),
        registry_dir=str(tmp_path),
        validation={"evidence_grade": "ic_only"},
        allow_ic_only=True,
    )
    entry = json.loads((tmp_path / "registry.json").read_text(encoding="utf-8"))[
        "expected_return"
    ]
    assert entry["evidence_grade"] == "ic_only"
    assert entry["validation"]["evidence_grade"] == "ic_only"


def test_train_dual_accept_ic_only_flag_controls_registration(monkeypatch) -> None:
    ic_only_report = _report(folds=3, performance_folds=0)

    # Default: refused, nothing fitted or saved.
    train_dual, state = _install_train_dual_doubles(
        monkeypatch, report=ic_only_report, intercept_save=True
    )
    assert train_dual.main() == 1
    assert state["saved"] == []
    assert state["fits"] == 0

    # Explicit opt-in: registered, and stamped ic_only end to end.
    train_dual, state = _install_train_dual_doubles(
        monkeypatch,
        report=ic_only_report,
        intercept_save=False,
        argv=("--accept-ic-only",),
    )
    assert train_dual.main() == 0
    assert state["fits"] == 1
    artifact = ModelRegistry().artifact("expected_return")
    assert artifact.validation["evidence_grade"] == "ic_only"


def test_gate_rejects_nonsense_thresholds() -> None:
    report = _report()
    with pytest.raises(ValueError, match="min_folds"):
        assert_validation_gate(report, min_folds=0)
    with pytest.raises(ValueError, match="min_performance_folds"):
        assert_validation_gate(report, min_performance_folds=-1)
