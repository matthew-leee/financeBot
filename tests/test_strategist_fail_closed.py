"""Fail-closed model dispatch for the interday strategist (SPEC-W1-06 / D2).

The strategist must never trade a "model" that is not the registered model. When
a model registry is configured and the ``expected_return`` role cannot serve a
finite prediction, the strategist:

  * logs ERROR and increments ``model_artifact_errors`` / ``model_failure_count``,
  * produces **no usable expected returns** (all-NaN -> every entry blocked at the
    tactical edge gate), and
  * substitutes the deterministic momentum estimate only when
    ``ALLOW_MODEL_FALLBACK=true`` was explicitly enabled (non-default, loud).

``model_registry=None`` remains the one legal deterministic path (offline /
legacy / unit-test construction).
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import config
from src.data import FeatureSnapshot
from src.model_io import ModelArtifactError as RegistryModelArtifactError
from src.model_io import ModelRegistry
from src.strategist import (
    DETERMINISTIC_ROLE_CONTRACT,
    MODEL_BACKED_ROLES,
    InterdayStrategist,
    ModelArtifactError,
    StrategistConfig,
    resolve_allow_model_fallback,
)

AS_OF = datetime(2026, 1, 2, 21, 0, tzinfo=timezone.utc)
SYMBOLS = ("AAA", "BBB")
LOGGER_NAME = "src.strategist"

# 0.6 * 0.10 + 0.4 * 0.20 = 0.14 ; 0.6 * 0.05 + 0.4 * 0.00 = 0.03
MOMENTUM = {"AAA": 0.14, "BBB": 0.03}


def _cfg(**overrides) -> StrategistConfig:
    base = dict(
        core_universe=SYMBOLS,
        hedge_universe=(),
        max_gross_exposure=1.0,
        max_net_exposure=0.6,
        max_symbol_weight=0.5,
        max_hedge_weight=0.5,
        volatility_target=0.12,
        covariance_halflife_days=63,
        covariance_shrinkage=0.0,
        covariance_eigen_floor=1e-10,
        risk_aversion=8.0,
        turnover_penalty_bps=0.0,
        hedge_decay_penalty_bps=0.0,
        min_hedge_effectiveness=0.15,
    )
    base.update(overrides)
    return StrategistConfig(**base)


def _frame() -> pd.DataFrame:
    """Interday features whose deterministic momentum is `MOMENTUM`."""
    return pd.DataFrame(
        {
            "ret_63": [0.10, 0.05],
            "ret_252": [0.20, 0.00],
            "vol_63": [0.20, 0.25],
            "drawdown_252": [-0.02, -0.03],
        },
        index=list(SYMBOLS),
    )


def _returns() -> pd.DataFrame:
    rng = np.random.default_rng(7)
    idx = pd.date_range("2025-01-01", periods=120, freq="D", tz="UTC")
    return pd.DataFrame(
        {
            "AAA": rng.normal(0.0010, 0.010, size=120),
            "BBB": rng.normal(0.0008, 0.012, size=120),
        },
        index=idx,
    )


class _FakeStore:
    """Offline feature/return store double."""

    def __init__(self, frame: pd.DataFrame | None = None) -> None:
        self._frame = _frame() if frame is None else frame
        self._returns = _returns()

    def build_interday_snapshot(self, *, universe, as_of, news_tau):
        frame = self._frame.reindex(list(universe)).fillna(0.0)
        return FeatureSnapshot(
            frame=frame, as_of=as_of, horizon="interday", lineage={"as_of": str(as_of)}
        )

    def return_panel(self, *, universe, as_of, lookback_days):
        return self._returns[[c for c in universe if c in self._returns.columns]]


class _RegistryDouble:
    """Minimal model-registry double with per-role behaviour."""

    def __init__(
        self,
        *,
        expected_return: object | None = None,
        expected_exception: BaseException | None = None,
        regime: object | None = None,
        regime_exception: BaseException | None = None,
    ) -> None:
        self._expected_return = expected_return
        self._expected_exception = expected_exception
        self._regime = regime
        self._regime_exception = regime_exception
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def predict(self, role: str, features: pd.DataFrame):
        self.calls.append((role, tuple(features.index)))
        if role == "expected_return":
            if self._expected_exception is not None:
                raise self._expected_exception
            if callable(self._expected_return):
                return self._expected_return(features)
            return self._expected_return
        if role == "regime":
            if self._regime_exception is not None:
                raise self._regime_exception
            return self._regime
        raise KeyError(role)


def _failing_registry(
    exc: BaseException | None = None, *, regime_exc: BaseException | None = None
) -> _RegistryDouble:
    return _RegistryDouble(
        expected_exception=exc or RuntimeError("booster file is truncated"),
        regime_exception=regime_exc,
        regime=pd.Series(["risk_on"]),
    )


def _healthy_registry(
    values: dict[str, float] | None = None,
) -> _RegistryDouble:
    values = {"AAA": 0.02, "BBB": 0.03} if values is None else values

    def _predict(features: pd.DataFrame) -> pd.Series:
        return pd.Series(values, dtype="float64").reindex(features.index)

    return _RegistryDouble(expected_return=_predict, regime=pd.Series(["risk_on"]))


def _corrupt_registry(tmp_path: Path) -> ModelRegistry:
    """A real `ModelRegistry` whose expected_return artifact is truncated JSON."""
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir()
    model_path = registry_dir / "expected_return.json"
    model_path.write_text('{"learner": {"objective": ', encoding="utf-8")  # truncated
    (registry_dir / "registry.json").write_text(
        json.dumps(
            {
                "expected_return": {
                    "model_path": str(model_path),
                    "feature_columns": ["ret_63", "ret_252", "vol_63"],
                    "horizon": "interday",
                    "estimator_type": "regressor",
                    "objective": "reg:squarederror",
                    "validation": {},
                    "trained_at": "2026-01-01T00:00:00+00:00",
                }
            }
        ),
        encoding="utf-8",
    )
    return ModelRegistry(str(registry_dir))


def _strategist(
    tmp_path: Path,
    *,
    registry=None,
    cfg: StrategistConfig | None = None,
    **kwargs,
) -> InterdayStrategist:
    return InterdayStrategist(
        config=cfg or _cfg(),
        feature_store=_FakeStore(),
        model_registry=registry,
        state_path=str(tmp_path / "strategist_state.json"),
        **kwargs,
    )


@pytest.fixture(autouse=True)
def _strict_by_default(monkeypatch):
    """Isolate the fallback flag: env unset and config default False per I7."""
    for name in ("ALLOW_MODEL_FALLBACK", "FINANCEBOT_ALLOW_MODEL_FALLBACK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "ALLOW_MODEL_FALLBACK", False, raising=False)


# ---------------------------------------------------------------------------
# SPEC-W1-06 I6 -- registry present + failing model => no usable expected returns
# ---------------------------------------------------------------------------


def test_registry_load_failure_does_not_return_momentum(tmp_path, caplog) -> None:
    """Corrupted artifact => no momentum values, ERROR logged, entries blocked."""
    registry = _corrupt_registry(tmp_path)
    strat = _strategist(tmp_path, registry=registry)

    with caplog.at_level(logging.ERROR, logger=LOGGER_NAME):
        matrix = strat.generate_allocation(as_of=AS_OF)

    # Telemetry: the failure is counted, not swallowed.
    assert strat.model_artifact_errors == 1
    assert strat.model_failure_count == 1
    errors = [rec for rec in caplog.records if rec.levelno >= logging.ERROR]
    assert any("expected_return model failed" in rec.getMessage() for rec in errors)

    # No row may carry a momentum estimate (nor any other finite edge).
    assert matrix.symbols() == set(SYMBOLS)
    for row in matrix.rows.values():
        assert row.expected_return is not None
        assert math.isnan(row.expected_return), row
        assert abs(row.target_weight) <= 1e-12
        # Everything is flat => the edge gate has nothing to enter.
        assert row.direction_bias == "flat"

    assert not any(
        math.isclose(row.expected_return, MOMENTUM[row.symbol])
        for row in matrix.rows.values()
    )
    assert matrix.diagnostics["expected_return_source"] == "fail_closed_nan"
    assert matrix.diagnostics["model_artifact_errors"] == 1.0
    assert matrix.diagnostics["allow_model_fallback"] == "false"


def test_momentum_fallback_never_used_for_expected_return_when_registry_present(
    tmp_path,
) -> None:
    """Registry present + failing predict => model_artifact_errors > 0, NaN outputs."""
    strat = _strategist(tmp_path, registry=_failing_registry())

    mu = strat.predict_expected_returns(_frame())

    assert strat.model_artifact_errors > 0
    assert strat.model_failure_count > 0
    assert len(mu) == len(SYMBOLS)
    assert mu.isna().all()
    assert not np.isfinite(mu.to_numpy(dtype="float64")).any()
    assert strat.last_expected_return_source == "fail_closed_nan"


def test_fallback_requires_explicit_flag(tmp_path, monkeypatch, capsys, caplog) -> None:
    """ALLOW_MODEL_FALLBACK=false => raises; =true => momentum + loud warning."""
    # 1) default (env unset): strict, no silent momentum.
    strict_strat = _strategist(tmp_path, registry=_failing_registry())
    assert strict_strat.allow_model_fallback is False
    with pytest.raises(ModelArtifactError) as excinfo:
        strict_strat.predict_expected_returns(_frame(), strict=True)
    assert "ALLOW_MODEL_FALLBACK is false" in str(excinfo.value)
    with pytest.raises(ModelArtifactError):
        strict_strat.generate_allocation(as_of=AS_OF, raise_on_model_error=True)
    strict_strat.model_artifact_errors = 0

    # 2) explicit env false: still strict (I7 requires an explicit opt-in).
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "false")
    env_false = _strategist(tmp_path, registry=_failing_registry())
    assert env_false.allow_model_fallback is False
    with pytest.raises(ModelArtifactError):
        env_false.predict_expected_returns(_frame(), strict=True)

    # 3) explicit env true: momentum plus a loud construction + usage warning.
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "true")
    capsys.readouterr()  # drop earlier output
    fallback_strat = _strategist(tmp_path, registry=_failing_registry())
    construction_output = capsys.readouterr().out
    assert "ALLOW_MODEL_FALLBACK=true" in construction_output
    assert "WARNING" in construction_output

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        mu = fallback_strat.predict_expected_returns(_frame())
    usage_output = capsys.readouterr().out
    assert "substituting the deterministic momentum estimate" in usage_output
    assert any(
        "substituting the deterministic momentum estimate" in rec.getMessage()
        for rec in caplog.records
    )

    assert fallback_strat.model_artifact_errors == 1
    assert fallback_strat.last_expected_return_source == "fallback_momentum"
    for symbol, expected in MOMENTUM.items():
        assert mu[symbol] == pytest.approx(expected, abs=1e-12)


def test_fail_closed_does_not_reuse_previous_weights(tmp_path) -> None:
    """Turnover smoothing must not resurrect yesterday's book when mu is NaN."""
    state_path = tmp_path / "strategist_state.json"
    state_path.write_text(
        '{"weights": {"AAA": 0.3, "BBB": 0.1}, "active_hedges": []}',
        encoding="utf-8",
    )
    strat = InterdayStrategist(
        config=_cfg(),
        feature_store=_FakeStore(),
        model_registry=_failing_registry(),
        state_path=str(state_path),
    )

    matrix = strat.generate_allocation(as_of=AS_OF)

    assert matrix.symbols() == set(SYMBOLS)
    for row in matrix.rows.values():
        assert abs(row.target_weight) <= 1e-12, row
        assert math.isnan(row.expected_return)


def test_repeated_fail_closed_runs_stay_nan(tmp_path) -> None:
    strat = _strategist(tmp_path, registry=_failing_registry())

    first = strat.generate_allocation(as_of=AS_OF)
    second = strat.generate_allocation(as_of=AS_OF)

    assert strat.model_artifact_errors == 2
    for matrix in (first, second):
        assert all(math.isnan(row.expected_return) for row in matrix.rows.values())


def test_generate_allocation_with_fallback_still_builds_rows(tmp_path, monkeypatch) -> None:
    """With the explicit flag the matrix is built from momentum (documented risk)."""
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "true")
    strat = _strategist(tmp_path, registry=_failing_registry())

    matrix = strat.generate_allocation(as_of=AS_OF)

    assert strat.model_artifact_errors == 1
    assert matrix.diagnostics["expected_return_source"] == "fallback_momentum"
    assert matrix.diagnostics["allow_model_fallback"] == "true"
    for row in matrix.rows.values():
        assert math.isclose(row.expected_return, MOMENTUM[row.symbol], abs_tol=1e-12)
    # Momentum here is positive, so the fallback path may size positions.
    assert any(abs(row.target_weight) > 0.0 for row in matrix.rows.values())


# ---------------------------------------------------------------------------
# Adversarial model-output cases
# ---------------------------------------------------------------------------


def test_all_nan_prediction_counts_as_failure(tmp_path) -> None:
    registry = _RegistryDouble(
        expected_return=pd.Series(np.nan, index=list(SYMBOLS)), regime=pd.Series(["risk_on"])
    )
    strat = _strategist(tmp_path, registry=registry)

    mu = strat.predict_expected_returns(_frame())

    assert strat.model_artifact_errors == 1
    assert mu.isna().all()


def test_all_inf_prediction_counts_as_failure(tmp_path) -> None:
    registry = _RegistryDouble(
        expected_return=pd.Series(np.inf, index=list(SYMBOLS)), regime=pd.Series(["risk_on"])
    )
    strat = _strategist(tmp_path, registry=registry)

    mu = strat.predict_expected_returns(_frame())

    assert strat.model_artifact_errors == 1
    assert mu.isna().all()


def test_wrong_shape_prediction_counts_as_failure(tmp_path) -> None:
    registry = _RegistryDouble(
        expected_return=np.array([0.01, 0.02, 0.03]), regime=pd.Series(["risk_on"])
    )
    strat = _strategist(tmp_path, registry=registry)

    mu = strat.predict_expected_returns(_frame())

    assert strat.model_artifact_errors == 1
    assert mu.isna().all()


def test_partial_nan_prediction_blocks_only_that_row(tmp_path) -> None:
    registry = _RegistryDouble(
        expected_return=pd.Series({"AAA": 0.02, "BBB": np.nan}),
        regime=pd.Series(["risk_on"]),
    )
    strat = _strategist(tmp_path, registry=registry)

    mu = strat.predict_expected_returns(_frame())

    # A partially usable prediction is not an artifact failure ...
    assert strat.model_artifact_errors == 0
    assert strat.last_expected_return_source == "registry"
    # ... but the unusable row stays NaN (fail closed at the edge gate).
    assert mu["AAA"] == pytest.approx(0.02, abs=1e-12)
    assert np.isnan(mu["BBB"])


def test_single_scalar_prediction_is_coerced(tmp_path) -> None:
    """A one-name frame with a scalar/array prediction still indexes correctly."""
    frame = _frame().iloc[[0]]
    registry = _RegistryDouble(
        expected_return=np.array([0.025]), regime=pd.Series(["risk_on"])
    )
    strat = _strategist(tmp_path, registry=registry, cfg=_cfg(core_universe=("AAA",)))

    mu = strat.predict_expected_returns(frame)

    assert strat.model_artifact_errors == 0
    assert mu["AAA"] == pytest.approx(0.025, abs=1e-12)


def test_counters_accumulate_across_failures(tmp_path) -> None:
    strat = _strategist(tmp_path, registry=_failing_registry())

    strat.predict_expected_returns(_frame())
    strat.predict_expected_returns(_frame())

    assert strat.model_artifact_errors == 2
    assert strat.model_failure_count == 2


def test_raise_on_model_error_propagates_registry_error(tmp_path) -> None:
    original = RegistryModelArtifactError("model registry is not ready")
    strat = _strategist(tmp_path, registry=_failing_registry(original))

    with pytest.raises(ModelArtifactError) as excinfo:
        strat.generate_allocation(as_of=AS_OF, raise_on_model_error=True)

    assert isinstance(excinfo.value, RegistryModelArtifactError)
    assert excinfo.value.__cause__ is original
    assert strat.model_artifact_errors == 1


# ---------------------------------------------------------------------------
# Healthy / no-registry paths
# ---------------------------------------------------------------------------


def test_healthy_registry_values_are_used_not_momentum(tmp_path) -> None:
    strat = _strategist(tmp_path, registry=_healthy_registry())

    mu = strat.predict_expected_returns(_frame())

    assert strat.model_artifact_errors == 0
    assert strat.last_expected_return_source == "registry"
    assert mu["AAA"] == pytest.approx(0.02, abs=1e-12)
    assert mu["BBB"] == pytest.approx(0.03, abs=1e-12)
    assert mu["AAA"] != pytest.approx(MOMENTUM["AAA"])


def test_registry_none_keeps_deterministic_momentum(tmp_path) -> None:
    """`model_registry=None` is the only legal deterministic path (offline use)."""
    strat = _strategist(tmp_path, registry=None)

    mu = strat.predict_expected_returns(_frame())

    assert strat.model_artifact_errors == 0
    assert strat.model_failure_count == 0
    assert strat.last_expected_return_source == "deterministic_momentum"
    for symbol, expected in MOMENTUM.items():
        assert mu[symbol] == pytest.approx(expected, abs=1e-12)

    matrix = strat.generate_allocation(as_of=AS_OF)
    assert matrix.diagnostics["expected_return_source"] == "deterministic_momentum"
    assert matrix.diagnostics["model_artifact_errors"] == 0.0


# ---------------------------------------------------------------------------
# I7 -- ALLOW_MODEL_FALLBACK default, precedence and parsing
# ---------------------------------------------------------------------------


def test_default_allow_model_fallback_is_false(tmp_path, capsys) -> None:
    """I7: the shipped default is strict, with no warning spam at construction."""
    assert resolve_allow_model_fallback(None, object()) is False
    strict_config = SimpleNamespace(ALLOW_MODEL_FALLBACK=False)
    assert resolve_allow_model_fallback(None, strict_config) is False

    strat = _strategist(tmp_path)
    assert strat.allow_model_fallback is False
    assert "ALLOW_MODEL_FALLBACK=true" not in capsys.readouterr().out


def test_allow_model_fallback_is_read_once_at_construction(
    tmp_path, monkeypatch
) -> None:
    """The flag is snapshotted: a later env change cannot flip an instance."""
    strat = _strategist(tmp_path)
    assert strat.allow_model_fallback is False

    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "true")
    assert strat.allow_model_fallback is False


def test_explicit_constructor_argument_wins_over_env(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "true")
    strat = _strategist(tmp_path, allow_model_fallback=False)
    assert strat.allow_model_fallback is False

    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "false")
    strat_on = _strategist(tmp_path, allow_model_fallback=True)
    assert strat_on.allow_model_fallback is True


def test_non_bool_explicit_argument_is_rejected(tmp_path) -> None:
    with pytest.raises(TypeError):
        _strategist(tmp_path, allow_model_fallback="yes")  # type: ignore[arg-type]


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on"])
def test_env_truthy_values_enable_fallback(raw, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", raw)
    assert _strategist(tmp_path).allow_model_fallback is True


@pytest.mark.parametrize("raw", ["0", "false", "False", " no ", "off"])
def test_env_falsy_values_keep_strict_mode(raw, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", raw)
    assert _strategist(tmp_path).allow_model_fallback is False


def test_unparseable_env_value_fails_closed(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "ture")
    strat = _strategist(tmp_path)
    assert strat.allow_model_fallback is False
    assert "unparseable ALLOW_MODEL_FALLBACK" in capsys.readouterr().out


def test_prefixed_env_var_takes_precedence(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("FINANCEBOT_ALLOW_MODEL_FALLBACK", "false")
    monkeypatch.setenv("ALLOW_MODEL_FALLBACK", "true")

    strat = _strategist(tmp_path)

    assert strat.allow_model_fallback is False
    assert "FINANCEBOT_ALLOW_MODEL_FALLBACK" in capsys.readouterr().out


def test_config_module_flag_is_used_when_env_absent() -> None:
    opted_in = SimpleNamespace(ALLOW_MODEL_FALLBACK=True)
    assert resolve_allow_model_fallback(None, opted_in) is True
    # A truthy non-bool is ambiguous configuration: fail closed.
    assert resolve_allow_model_fallback(None, SimpleNamespace(ALLOW_MODEL_FALLBACK=1)) is False


# ---------------------------------------------------------------------------
# Deterministic regime contract (SPEC-W1-06 role declaration)
# ---------------------------------------------------------------------------


def test_deterministic_role_contract_declares_regime() -> None:
    assert DETERMINISTIC_ROLE_CONTRACT == {
        "regime": "deterministic: src/strategist.py _classify_regime(features); no artifact"
    }
    assert "expected_return" in MODEL_BACKED_ROLES
    assert "regime" not in MODEL_BACKED_ROLES


def test_regime_is_deterministic_when_regime_model_fails(tmp_path) -> None:
    registry = _RegistryDouble(
        expected_return=pd.Series({"AAA": 0.02, "BBB": 0.03}),
        regime_exception=RuntimeError("regime classifier missing"),
    )
    strat = _strategist(tmp_path, registry=registry)

    # Deterministic ladder: shallow drawdown + moderate vol => risk_on.
    assert strat.predict_regime(_frame()) == "risk_on"


def test_unknown_regime_label_falls_back_to_deterministic(tmp_path) -> None:
    registry = _RegistryDouble(
        expected_return=pd.Series({"AAA": 0.02, "BBB": 0.03}),
        regime=pd.Series(["bull_market"]),
    )
    strat = _strategist(tmp_path, registry=registry)

    assert strat.predict_regime(_frame()) == "risk_on"


def test_known_registry_regime_is_advisory_override(tmp_path) -> None:
    registry = _RegistryDouble(
        expected_return=pd.Series({"AAA": 0.02, "BBB": 0.03}),
        regime=pd.Series(["crisis"]),
    )
    strat = _strategist(tmp_path, registry=registry)

    assert strat.predict_regime(_frame()) == "crisis"
