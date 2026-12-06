from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src.data import FeatureSnapshot
from src.strategist import (
    InterdayStrategist,
    StrategistConfig,
    TargetAllocation,
)


def _cfg(**overrides) -> StrategistConfig:
    base = dict(
        core_universe=("AAA",),
        hedge_universe=("HDG",),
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


def _strategist(cfg) -> InterdayStrategist:
    return InterdayStrategist(config=cfg, feature_store=object(), model_registry=None)


def _cov(aaa_var, hdg_var, cov_ah):
    return pd.DataFrame(
        [[aaa_var, cov_ah], [cov_ah, hdg_var]],
        index=["AAA", "HDG"],
        columns=["AAA", "HDG"],
    )


def test_negative_covariance_inverse_etf_gives_positive_hedge(monkeypatch) -> None:
    # SPEC-W7-01 item 6: the overlay is gated on the explicit operator flag.
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True, raising=False)
    strat = _strategist(_cfg(hedge_decay_penalty_bps=0.0))
    cov = _cov(0.04, 0.04, -0.03)  # inverse ETF: negative covariance to core
    core = pd.Series({"AAA": 0.2})
    overlay = strat.compute_portfolio_hedge_overlay(core_weights=core, covariance=cov)
    assert overlay["HDG"] > 0.0


def test_zero_hedge_variance_returns_zero_hedge() -> None:
    strat = _strategist(_cfg())
    # Pair hedge ratio must be zero when hedge variance ~ 0.
    cov = _cov(0.04, 0.0, 0.0)
    ratio = strat.compute_pair_hedge_ratio(
        target_symbol="AAA", hedge_symbol="HDG", covariance=cov
    )
    assert ratio == 0.0


def test_singular_covariance_uses_pseudo_inverse_safely() -> None:
    strat = _strategist(_cfg())
    # Perfectly collinear -> singular covariance. pinv must keep this finite.
    cov = pd.DataFrame(
        [[0.04, 0.04], [0.04, 0.04]], index=["AAA", "HDG"], columns=["AAA", "HDG"]
    )
    core = pd.Series({"AAA": 0.2})
    overlay = strat.compute_portfolio_hedge_overlay(core_weights=core, covariance=cov)
    assert np.isfinite(overlay["HDG"])


def test_low_hedge_effectiveness_chooses_no_hedge() -> None:
    strat = _strategist(_cfg(min_hedge_effectiveness=0.5))
    # Very weak covariance -> variance reduction below the effectiveness bar.
    cov = _cov(0.04, 0.04, -0.0002)
    core = pd.Series({"AAA": 0.2})
    overlay = strat.compute_portfolio_hedge_overlay(core_weights=core, covariance=cov)
    assert overlay["HDG"] == 0.0


class _FakeFeatureStore:
    """Deterministic offline feature store double for the strategist."""

    def __init__(self, frame: pd.DataFrame, returns: pd.DataFrame) -> None:
        self._frame = frame
        self._returns = returns

    def build_interday_snapshot(self, *, universe, as_of, news_tau):
        frame = self._frame.reindex(list(universe)).fillna(0.0)
        return FeatureSnapshot(
            frame=frame, as_of=as_of, horizon="interday", lineage={"as_of": str(as_of)}
        )

    def return_panel(self, *, universe, as_of, lookback_days):
        return self._returns[[c for c in universe if c in self._returns.columns]]


def test_previously_held_hedge_exits_with_target_zero(tmp_path) -> None:
    cfg = _cfg()
    # Returns where HDG is essentially uncorrelated -> no hedge is selected now.
    rng = np.random.default_rng(1)
    idx = pd.date_range("2025-01-01", periods=120, freq="D", tz="UTC")
    returns = pd.DataFrame(
        {
            "AAA": rng.normal(0.001, 0.01, size=120),
            "HDG": rng.normal(0.0, 0.01, size=120),
        },
        index=idx,
    )
    frame = pd.DataFrame({"ret_63": [0.05, 0.0]}, index=["AAA", "HDG"])
    store = _FakeFeatureStore(frame, returns)

    state_path = tmp_path / "strategist_state.json"
    # Seed prior state: HDG was an active hedge last run.
    state_path.write_text('{"weights": {"HDG": 0.1}, "active_hedges": ["HDG"]}', encoding="utf-8")

    strat = InterdayStrategist(
        config=cfg, feature_store=store, model_registry=None, state_path=str(state_path)
    )
    matrix = strat.generate_allocation(as_of=datetime(2026, 1, 1, tzinfo=timezone.utc))

    assert "HDG" in matrix.symbols()
    assert abs(matrix.get("HDG").target_weight) < 1e-9
    assert matrix.get("HDG").direction_bias == "flat"


def test_covariance_is_psd() -> None:
    strat = _strategist(_cfg(covariance_shrinkage=0.2))
    rng = np.random.default_rng(0)
    idx = pd.date_range("2025-01-01", periods=100, freq="D", tz="UTC")
    returns = pd.DataFrame(
        {"AAA": rng.normal(0, 0.01, 100), "HDG": rng.normal(0, 0.01, 100)}, index=idx
    )
    cov = strat.estimate_covariance(returns, halflife_days=63, shrinkage=0.2)
    eigvals = np.linalg.eigvalsh(cov.to_numpy())
    assert (eigvals >= -1e-9).all()


# ---------------------------------------------------------------------------
# SPEC-W1-08 P0-A -- TargetAllocation horizon/as_of contract
# ---------------------------------------------------------------------------

AS_OF = datetime(2026, 1, 2, 21, 0, tzinfo=timezone.utc)


def _target(**overrides) -> TargetAllocation:
    base = dict(
        symbol="AAA",
        target_weight=0.10,
        min_weight=0.05,
        max_weight=0.15,
        direction_bias="long",
        volatility_ceiling=0.12,
        rebalance_priority=0.10,
        horizon_days=5,
        as_of=AS_OF,
    )
    base.update(overrides)
    return TargetAllocation(**base)


def test_target_allocation_requires_horizon_days_and_as_of() -> None:
    """I7: no silent horizon default -- omission is a clear TypeError."""
    with pytest.raises(TypeError) as excinfo:
        TargetAllocation(
            symbol="AAA",
            target_weight=0.1,
            min_weight=0.0,
            max_weight=0.2,
            direction_bias="long",
            volatility_ceiling=0.12,
            rebalance_priority=0.1,
        )
    message = str(excinfo.value)
    assert "horizon_days" in message and "as_of" in message


def test_target_allocation_rejects_bool_horizon() -> None:
    # bool is an int subclass: True must not be accepted as horizon_days=1.
    with pytest.raises(TypeError):
        _target(horizon_days=True)


@pytest.mark.parametrize("bad_horizon", [5.0, "5", None])
def test_target_allocation_rejects_non_int_horizon(bad_horizon) -> None:
    with pytest.raises(TypeError):
        _target(horizon_days=bad_horizon)


@pytest.mark.parametrize("bad_horizon", [0, -3])
def test_target_allocation_rejects_sub_day_horizon(bad_horizon) -> None:
    with pytest.raises(ValueError):
        _target(horizon_days=bad_horizon)


@pytest.mark.parametrize("bad_as_of", ["2026-01-02T21:00:00+00:00", None, 0])
def test_target_allocation_rejects_non_datetime_as_of(bad_as_of) -> None:
    with pytest.raises(TypeError):
        _target(as_of=bad_as_of)


def test_target_allocation_rejects_naive_as_of() -> None:
    with pytest.raises(ValueError):
        _target(as_of=datetime(2026, 1, 2, 21, 0))


def test_target_allocation_accepts_aware_non_utc_as_of() -> None:
    row = _target(as_of=datetime(2026, 1, 2, 23, 0, tzinfo=timezone(timedelta(hours=2))))
    assert row.horizon_days == 5
    assert row.as_of.utcoffset() == timedelta(hours=2)


def test_target_allocation_is_keyword_only() -> None:
    """Positional construction must not silently re-bind legacy fields."""
    with pytest.raises(TypeError):
        TargetAllocation(  # type: ignore[misc]
            "AAA", 0.1, 0.0, 0.2, "long", 0.12, 0.1, 5, AS_OF
        )


def test_strategist_config_horizon_defaults_to_interday_horizon() -> None:
    assert _cfg().horizon_days == 5


@pytest.mark.parametrize("bad_horizon", [0, -1, True, 2.5])
def test_strategist_config_rejects_invalid_horizon(bad_horizon) -> None:
    with pytest.raises((TypeError, ValueError)):
        _cfg(horizon_days=bad_horizon)


def test_strategist_config_from_config_reads_horizon_override(monkeypatch) -> None:
    monkeypatch.setattr(config, "STRATEGIST_HORIZON_DAYS", 7, raising=False)
    assert StrategistConfig.from_config().horizon_days == 7


def _allocation_strategist(tmp_path, cfg: StrategistConfig) -> InterdayStrategist:
    rng = np.random.default_rng(1)
    idx = pd.date_range("2025-01-01", periods=120, freq="D", tz="UTC")
    returns = pd.DataFrame(
        {
            "AAA": rng.normal(0.001, 0.01, size=120),
            "HDG": rng.normal(0.0, 0.01, size=120),
        },
        index=idx,
    )
    frame = pd.DataFrame({"ret_63": [0.05, 0.0]}, index=["AAA", "HDG"])
    state_path = tmp_path / "strategist_state.json"
    state_path.write_text(
        '{"weights": {"HDG": 0.1}, "active_hedges": ["HDG"]}', encoding="utf-8"
    )
    return InterdayStrategist(
        config=cfg,
        feature_store=_FakeFeatureStore(frame, returns),
        model_registry=None,
        state_path=str(state_path),
    )


def test_generate_allocation_propagates_horizon_and_as_of(tmp_path) -> None:
    strat = _allocation_strategist(tmp_path, _cfg())

    matrix = strat.generate_allocation(as_of=AS_OF)

    # Includes the orphaned-hedge zero row built in generate_allocation itself.
    assert "HDG" in matrix.symbols()
    for row in matrix.rows.values():
        assert row.horizon_days == 5
        assert row.as_of == AS_OF
        assert row.as_of.tzinfo is not None
    assert matrix.diagnostics["horizon_days"] == 5.0


def test_horizon_override_flows_to_every_row(tmp_path) -> None:
    strat = _allocation_strategist(tmp_path, _cfg(horizon_days=3))

    matrix = strat.generate_allocation(as_of=AS_OF)

    assert {row.horizon_days for row in matrix.rows.values()} == {3}
    assert matrix.diagnostics["horizon_days"] == 3.0


def test_build_target_rows_requires_as_of(tmp_path) -> None:
    strat = _allocation_strategist(tmp_path, _cfg())
    combined = pd.Series({"AAA": 0.1}, dtype="float64")
    mu = pd.Series({"AAA": 0.01}, dtype="float64")
    covariance = pd.DataFrame([[0.04]], index=["AAA"], columns=["AAA"])

    empty = pd.Series(dtype="float64")
    with pytest.raises(TypeError):
        strat.build_target_rows(  # type: ignore[call-arg]
            combined, mu, covariance, "risk_on", empty
        )

    rows = strat.build_target_rows(
        combined,
        mu,
        covariance,
        "risk_on",
        empty,
        as_of=AS_OF,
    )
    assert rows["AAA"].horizon_days == 5
    assert rows["AAA"].as_of == AS_OF
    assert rows["AAA"].expected_return == pytest.approx(0.01)


def test_allocation_matrix_to_dict_exposes_horizon_metadata(tmp_path) -> None:
    strat = _allocation_strategist(tmp_path, _cfg(horizon_days=4))

    payload = strat.generate_allocation(as_of=AS_OF).to_dict()

    for row in payload["rows"].values():
        assert row["horizon_days"] == 4
        assert row["as_of"] == AS_OF.isoformat()
