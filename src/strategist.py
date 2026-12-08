"""
Interday Strategist -- daily structural portfolio construction.

The strategist is the *slow* brain of the dual-horizon engine. Once per day (or
on a macro/filing/news release trigger) it turns point-in-time interday features
into a target AllocationMatrix: per-symbol target weights, intraday envelopes,
and a covariance-derived hedge overlay. The intraday tactical executor may only
trade *inside* the envelopes this module emits -- it can never widen risk.

Design guarantees:
  * No broker access. This class is pure portfolio math over PIT features.
  * Covariance is EWMA + shrinkage + PSD eigen-floored, so it is always usable.
  * Hedging is covariance-based (min-variance overlay), not noisy 30-day Pearson.
  * A hedge is only kept if it clears a variance-reduction effectiveness bar.
  * Hedges that are no longer needed are emitted with target_weight 0 so the
    executor can exit them (fixes the orphaned-hedge bug).

Role contracts (SPEC-W1-06 D2 / SPEC-W1-08 P0-A):
  * `expected_return` is MODEL-BACKED whenever a registry is configured. A
    load/predict failure is fail-closed: ERROR is logged, `model_artifact_errors`
    / `model_failure_count` are incremented, and the strategist produces NO
    usable expected returns (all-NaN, so the tactical edge gate refuses every
    entry). The deterministic momentum estimate is used only when the strategist
    was built without a registry (`model_registry is None`) or when
    `ALLOW_MODEL_FALLBACK=true` was set explicitly (non-default, logged loudly).
  * `regime` is DETERMINISTIC -- see `DETERMINISTIC_ROLE_CONTRACT`: the ladder in
    `_classify_regime` is always computable from the interday feature frame and
    never depends on an artifact. The registry's optional `regime` role is an
    advisory override that only tightens gross exposure; when it is absent,
    fails, or emits an unknown label the deterministic classifier is used.
  * Every `TargetAllocation` carries `horizon_days` + `as_of` so the tactical layer
    can compare a multi-day expected return against a per-day cost hurdle and
    fail closed on a stale allocation. Both are REQUIRED (no silent
    `horizon_days=1` default) and validated at construction.
"""

from __future__ import annotations

import json
import logging
import math
import numbers
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Mapping, Protocol

import numpy as np
import pandas as pd

import config

# Re-exported so callers/tests can catch the fail-closed dispatch error from
# either module, and so registry errors (same class) propagate unchanged.
from src.catalyst_scanner import evaluate_catalyst_exit as _evaluate_catalyst_exit
from src.model_io import ModelArtifactError
from src.rate_guard import apply_rate_guard, evaluate_rate_guard

__all__ = [
    "AllocationMatrix",
    "CATALYST_SGOV_SYMBOL",
    "DETERMINISTIC_ROLE_CONTRACT",
    "DirectionBias",
    "InterdayStrategist",
    "MAX_CATALYST_PAIRWISE_CORRELATION",
    "MAX_CATALYST_SYMBOL_WEIGHT",
    "MODEL_BACKED_ROLES",
    "ModelArtifactError",
    "OFFENSIVE_CATALYST_FULL_EQUITY",
    "OFFENSIVE_CATALYST_FULL_SLOTS",
    "OFFENSIVE_CATALYST_MID_SLOTS",
    "OFFENSIVE_CATALYST_MIN_EQUITY",
    "OffensiveCatalystAllocation",
    "PortfolioStrategist",
    "StrategistConfig",
    "TargetAllocation",
    "VOLATILITY_TARGET_ANNUAL",
    "allocate_offensive_catalysts",
    "resolve_allow_model_fallback",
]

DirectionBias = Literal["long", "short", "flat", "hedge"]

_EPS = 1e-12

_LOGGER = logging.getLogger(__name__)

# Intel v2 snapshot columns (SPEC-W3-10) consumed as diagnostics only.
# Mirror of ``src.intel.service.INTEL_FEATURE_FIELDS`` (kept local to avoid
# an import edge from the strategist into the intel service).
_INTEL_FEATURE_FIELDS: tuple[str, ...] = (
    "intel:entity_precision",
    "intel:novelty_weighted_count",
    "intel:material_8k_count_5d",
    "intel:insider_cluster_score_14d",
    "intel:gpr_shock_z",
    "intel:gdelt_shock_intensity",
    "intel:causal_horizon_mode",
)

# Auditable declaration of which strategist roles are deterministic (no artifact)
# and exactly where the deterministic value comes from. Consumed by ops/audit
# tooling; keep in sync with the implementation.
DETERMINISTIC_ROLE_CONTRACT: dict[str, str] = {
    "regime": "deterministic: src/strategist.py _classify_regime(features); no artifact",
}

# Roles that must come from a registry artifact when one is configured: these
# may never be silently replaced by a heuristic estimate (SPEC-W1-06 D2).
MODEL_BACKED_ROLES: tuple[str, ...] = ("expected_return",)

# Regime labels understood by `enforce_portfolio_constraints`.
_KNOWN_REGIMES: frozenset[str] = frozenset(
    {"risk_on", "growth_slowdown", "inflation_shock", "liquidity_stress", "crisis"}
)

# Default holding horizon for the interday strategist. Deliberately explicit:
# an interday expected return is a ~1 week estimate, not a 1 day estimate, so a
# silent default of 1 would understate the required edge (SPEC-W1-08 P0-A).
DEFAULT_HORIZON_DAYS = 5

# -- SPEC-W7-04 concentrated offensive catalyst sleeve -----------------------
# Alpaca catalyst capital is a concentrated, risk-budgeted long-only book:
# four to five slots at $2.5k-$5k, six to eight at $5k+, never more than 25%
# of equity in one symbol, and SGOV only as the unallocated residual.
CATALYST_SGOV_SYMBOL = "SGOV"
OFFENSIVE_CATALYST_MIN_EQUITY = 2_500.0
OFFENSIVE_CATALYST_FULL_EQUITY = 5_000.0
OFFENSIVE_CATALYST_MID_SLOTS: tuple[int, int] = (4, 5)
OFFENSIVE_CATALYST_FULL_SLOTS: tuple[int, int] = (6, 8)
MAX_CATALYST_SYMBOL_WEIGHT = 0.25
VOLATILITY_TARGET_ANNUAL = 0.25
MAX_CATALYST_PAIRWISE_CORRELATION = 0.85

_TRUTHY_ENV = frozenset({"1", "true", "t", "yes", "y", "on"})
_FALSY_ENV = frozenset({"0", "false", "f", "no", "n", "off"})


def _nan_return_series(index: pd.Index) -> pd.Series:
    """All-NaN expected returns: the fail-closed 'no usable edge' sentinel."""
    return pd.Series(np.nan, index=index, dtype="float64")


def _parse_matrix_datetime(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp from a persisted allocation matrix."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _optional_matrix_float(value: object) -> float | None:
    """Coerce a persisted optional numeric field (``None`` stays ``None``)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _diagnostic_number(value: float | None) -> float | str:
    """Diagnostics serialize ``None`` as an explicit ``"unknown"`` string."""
    return "unknown" if value is None else float(value)


@dataclass(frozen=True)
class StrategistConfig:
    """Configuration for daily structural allocation."""

    core_universe: tuple[str, ...]
    hedge_universe: tuple[str, ...]
    max_gross_exposure: float
    max_net_exposure: float
    max_symbol_weight: float
    max_hedge_weight: float
    volatility_target: float
    covariance_halflife_days: int
    covariance_shrinkage: float
    covariance_eigen_floor: float
    risk_aversion: float
    turnover_penalty_bps: float
    hedge_decay_penalty_bps: float
    min_hedge_effectiveness: float
    news_tau_days: float = float(config.NEWS_TAU_DAYS)
    allow_core_shorts: bool = False
    use_max_sharpe: bool = bool(getattr(config, "USE_MAX_SHARPE_CORE", True))
    max_sharpe_iterations: int = 200
    # Holding horizon of the expected-return estimate, propagated into every
    # TargetAllocation so the tactical edge gate can scale its hurdle per day.
    horizon_days: int = DEFAULT_HORIZON_DAYS

    def __post_init__(self) -> None:
        if isinstance(self.horizon_days, bool) or not isinstance(self.horizon_days, int):
            raise TypeError(
                "StrategistConfig.horizon_days must be an int (days), got "
                f"{type(self.horizon_days).__name__}: {self.horizon_days!r}."
            )
        if self.horizon_days < 1:
            raise ValueError(
                f"StrategistConfig.horizon_days must be >= 1, got {self.horizon_days}."
            )

    @classmethod
    def from_config(cls, *, core_universe=None) -> "StrategistConfig":
        """Build a StrategistConfig from the central config module constants."""
        return cls(
            core_universe=tuple(core_universe) if core_universe is not None else config.CORE_UNIVERSE,
            hedge_universe=config.HEDGE_UNIVERSE,
            max_gross_exposure=config.MAX_GROSS_EXPOSURE,
            max_net_exposure=config.MAX_NET_EXPOSURE,
            max_symbol_weight=config.MAX_SYMBOL_WEIGHT,
            max_hedge_weight=config.MAX_HEDGE_WEIGHT,
            volatility_target=config.VOLATILITY_TARGET_ANNUAL,
            covariance_halflife_days=config.COVARIANCE_HALFLIFE_DAYS,
            covariance_shrinkage=config.COVARIANCE_SHRINKAGE,
            covariance_eigen_floor=config.COVARIANCE_EIGEN_FLOOR,
            risk_aversion=config.RISK_AVERSION,
            turnover_penalty_bps=config.TURNOVER_PENALTY_BPS,
            hedge_decay_penalty_bps=config.HEDGE_DECAY_PENALTY_BPS,
            min_hedge_effectiveness=config.MIN_HEDGE_EFFECTIVENESS,
            news_tau_days=float(config.NEWS_TAU_DAYS),
            use_max_sharpe=bool(getattr(config, "USE_MAX_SHARPE_CORE", True)),
            horizon_days=int(
                getattr(config, "STRATEGIST_HORIZON_DAYS", DEFAULT_HORIZON_DAYS)
            ),
        )


@dataclass(frozen=True, kw_only=True)
class TargetAllocation:
    """One target allocation row (desired weight + intraday envelope + horizon).

    `horizon_days` and `as_of` are REQUIRED keyword-only fields (SPEC-W1-08 I7):
    omitting either raises a `TypeError`, never a silent `horizon_days=1`. The
    tactical executor needs the horizon to compare the expected return against a
    per-day cost hurdle, and needs `as_of` to refuse a stale allocation.
    Keyword-only construction also prevents a positional caller from silently
    re-binding the older fields to the new ones.
    """

    symbol: str
    target_weight: float
    min_weight: float
    max_weight: float
    direction_bias: DirectionBias
    volatility_ceiling: float
    rebalance_priority: float
    horizon_days: int
    as_of: datetime
    hedge_for: str | None = None
    hedge_ratio: float | None = None
    expected_return: float | None = None
    expected_volatility: float | None = None
    # Set by the macro rate/credit guard (SPEC-W2-03) when this symbol is
    # blocked, e.g. ``"rate_guard:stale"`` or ``"rate_guard:credit_stress"``.
    # The tactical executor refuses an exposure-increasing order whenever it is
    # non-empty, so a blocked target can never be re-entered from a stale
    # matrix. ``None`` means the row is not rate-guard blocked.
    guard_reason: str | None = None

    def __post_init__(self) -> None:
        horizon = self.horizon_days
        if isinstance(horizon, bool) or not isinstance(horizon, int):
            raise TypeError(
                "TargetAllocation.horizon_days must be an int number of days, got "
                f"{type(horizon).__name__}: {horizon!r} (SPEC-W1-08 I7: the horizon "
                "drives the edge hurdle and may never be guessed)."
            )
        if horizon < 1:
            raise ValueError(
                f"TargetAllocation.horizon_days must be >= 1, got {horizon} "
                "(SPEC-W1-08: a sub-day horizon has no per-day cost hurdle)."
            )
        if not isinstance(self.as_of, datetime):
            raise TypeError(
                "TargetAllocation.as_of must be a datetime, got "
                f"{type(self.as_of).__name__}: {self.as_of!r} (SPEC-W1-08 I5: a "
                "missing as_of cannot be staleness-checked)."
            )
        if self.as_of.tzinfo is None or self.as_of.utcoffset() is None:
            raise ValueError(
                "TargetAllocation.as_of must be timezone-aware (UTC) so staleness "
                f"is comparable to the executor clock, got {self.as_of.isoformat()!r}."
            )


@dataclass(frozen=True)
class AllocationMatrix:
    """Daily structural target allocation."""

    as_of: datetime
    rows: dict[str, TargetAllocation]
    covariance_version: str
    feature_snapshot_id: str
    regime: str
    diagnostics: dict[str, float | str] = field(default_factory=dict)

    def symbols(self) -> set[str]:
        """Return symbols explicitly controlled by this matrix."""
        return set(self.rows)

    def get(self, symbol: str) -> TargetAllocation | None:
        """Return allocation row for symbol, if present."""
        return self.rows.get(symbol)

    def to_dict(self) -> dict:
        """JSON-serializable view for persistence / inspection."""
        return {
            "as_of": self.as_of.isoformat(),
            "covariance_version": self.covariance_version,
            "feature_snapshot_id": self.feature_snapshot_id,
            "regime": self.regime,
            "diagnostics": self.diagnostics,
            "rows": {
                sym: {
                    "symbol": r.symbol,
                    "target_weight": r.target_weight,
                    "min_weight": r.min_weight,
                    "max_weight": r.max_weight,
                    "direction_bias": r.direction_bias,
                    "volatility_ceiling": r.volatility_ceiling,
                    "rebalance_priority": r.rebalance_priority,
                    "horizon_days": r.horizon_days,
                    "as_of": r.as_of.isoformat(),
                    "hedge_for": r.hedge_for,
                    "hedge_ratio": r.hedge_ratio,
                    "expected_return": r.expected_return,
                    "expected_volatility": r.expected_volatility,
                    "guard_reason": r.guard_reason,
                }
                for sym, r in self.rows.items()
            },
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "AllocationMatrix":
        """Rehydrate a matrix persisted with :meth:`to_dict` (JSON round-trip).

        The inverse is intentionally strict about the fields that drive live
        risk decisions: a missing/invalid top-level ``as_of`` or a malformed
        row raises instead of guessing. Optional guard metadata
        (``guard_reason``) defaults to ``None`` so matrices written before
        SPEC-W2-03 still load, and a blocked row keeps its reason after a JSON
        round-trip so the executor's entry refusal survives a restart.
        """
        if not isinstance(payload, Mapping):
            raise TypeError(
                "AllocationMatrix.from_dict expects a mapping, got "
                f"{type(payload).__name__}."
            )
        matrix_as_of = _parse_matrix_datetime(payload.get("as_of"))
        if matrix_as_of is None:
            raise ValueError(
                "AllocationMatrix.from_dict requires an ISO-8601 'as_of' "
                "timestamp (staleness checks may never be skipped)."
            )

        raw_rows = payload.get("rows") or {}
        if not isinstance(raw_rows, Mapping):
            raise ValueError(
                "AllocationMatrix.from_dict received non-mapping 'rows' "
                f"({type(raw_rows).__name__})."
            )
        rows: dict[str, TargetAllocation] = {}
        for key, raw in raw_rows.items():
            if not isinstance(raw, Mapping):
                raise ValueError(
                    f"AllocationMatrix.from_dict row {key!r} is not a mapping."
                )
            row_as_of = _parse_matrix_datetime(raw.get("as_of")) or matrix_as_of
            rows[str(key)] = TargetAllocation(
                symbol=str(raw.get("symbol") or key),
                target_weight=float(raw.get("target_weight", 0.0)),  # type: ignore[arg-type]
                min_weight=float(raw.get("min_weight", 0.0)),  # type: ignore[arg-type]
                max_weight=float(raw.get("max_weight", 0.0)),  # type: ignore[arg-type]
                direction_bias=str(raw.get("direction_bias") or "flat"),  # type: ignore[arg-type]
                volatility_ceiling=float(raw.get("volatility_ceiling", 0.0)),  # type: ignore[arg-type]
                rebalance_priority=float(raw.get("rebalance_priority", 0.0)),  # type: ignore[arg-type]
                horizon_days=int(raw.get("horizon_days", 1)),  # type: ignore[arg-type]
                as_of=row_as_of,
                hedge_for=raw.get("hedge_for"),  # type: ignore[arg-type]
                hedge_ratio=_optional_matrix_float(raw.get("hedge_ratio")),
                expected_return=_optional_matrix_float(raw.get("expected_return")),
                expected_volatility=_optional_matrix_float(
                    raw.get("expected_volatility")
                ),
                guard_reason=raw.get("guard_reason"),  # type: ignore[arg-type]
            )

        raw_diagnostics = payload.get("diagnostics") or {}
        diagnostics = (
            dict(raw_diagnostics) if isinstance(raw_diagnostics, Mapping) else {}
        )
        return cls(
            as_of=matrix_as_of,
            rows=rows,
            covariance_version=str(payload.get("covariance_version") or ""),
            feature_snapshot_id=str(payload.get("feature_snapshot_id") or ""),
            regime=str(payload.get("regime") or ""),
            diagnostics=diagnostics,
        )


class FeatureStoreLike(Protocol):
    def build_interday_snapshot(self, *, universe, as_of, news_tau): ...

    def return_panel(self, *, universe, as_of, lookback_days): ...


class ModelRegistryLike(Protocol):
    def predict(self, role: str, features: pd.DataFrame) -> pd.Series: ...


def _parse_bool_env(name: str, raw: str) -> bool | None:
    """Parse a boolean env flag; unparseable values fail closed (None -> default).

    A typo such as `ALLOW_MODEL_FALLBACK=ture` must not enable a non-production
    fallback, so it is reported loudly and treated as "not set" (default False).
    """
    value = str(raw).strip().lower()
    if value in _TRUTHY_ENV:
        return True
    if value in _FALSY_ENV:
        return False
    message = (
        f"[strategist] WARNING: ignoring unparseable {name}={raw!r}; expected one "
        f"of {sorted(_TRUTHY_ENV | _FALSY_ENV)}. Failing closed to the default."
    )
    print(message)
    _LOGGER.warning(message)
    return None


def resolve_allow_model_fallback(
    explicit: bool | None,
    config_obj: object | None = None,
) -> bool:
    """Resolve the `ALLOW_MODEL_FALLBACK` switch once, at construction.

    Precedence (first match wins):
      1. explicit constructor argument,
      2. env `FINANCEBOT_ALLOW_MODEL_FALLBACK`,
      3. env `ALLOW_MODEL_FALLBACK`,
      4. `config.ALLOW_MODEL_FALLBACK` when the config module defines it,
      5. `False`  <-- the production default (SPEC-W1-06 I7).
    """
    if explicit is not None:
        if not isinstance(explicit, bool):
            raise TypeError(
                "allow_model_fallback must be a bool or None, got "
                f"{type(explicit).__name__}: {explicit!r}."
            )
        return explicit

    prefixed = os.environ.get("FINANCEBOT_ALLOW_MODEL_FALLBACK")
    plain = os.environ.get("ALLOW_MODEL_FALLBACK")
    prefixed_value = (
        _parse_bool_env("FINANCEBOT_ALLOW_MODEL_FALLBACK", prefixed)
        if prefixed is not None
        else None
    )
    plain_value = (
        _parse_bool_env("ALLOW_MODEL_FALLBACK", plain) if plain is not None else None
    )
    if (
        prefixed_value is not None
        and plain_value is not None
        and prefixed_value != plain_value
    ):
        message = (
            "[strategist] WARNING: FINANCEBOT_ALLOW_MODEL_FALLBACK "
            f"({prefixed_value}) overrides ALLOW_MODEL_FALLBACK ({plain_value}); "
            "set only one of them."
        )
        print(message)
        _LOGGER.warning(message)
    if prefixed_value is not None:
        return prefixed_value
    if plain_value is not None:
        return plain_value

    from_config = getattr(config_obj, "ALLOW_MODEL_FALLBACK", False)
    if isinstance(from_config, bool):
        return from_config
    return False


def _psd_floor(matrix: np.ndarray, eigen_floor: float) -> np.ndarray:
    """Symmetrize and floor eigenvalues so the matrix is positive semidefinite."""
    sym = (matrix + matrix.T) / 2.0
    vals, vecs = np.linalg.eigh(sym)
    vals = np.clip(vals, eigen_floor, None)
    return vecs @ np.diag(vals) @ vecs.T


@dataclass(frozen=True)
class CatalystSlotAllocation:
    """One selected concentrated catalyst slot (weights are fractions of equity)."""

    symbol: str
    weight: float
    expected_return: float
    expected_volatility: float
    intel_score: float
    catalyst_type: str


@dataclass(frozen=True)
class OffensiveCatalystAllocation:
    """Deterministic concentrated catalyst book + SGOV residual evidence."""

    equity: float
    as_of: datetime | None
    slots: tuple[CatalystSlotAllocation, ...]
    weights: dict[str, float]
    sgov_symbol: str
    sgov_weight: float
    sgov_notional: float
    gross_weight: float
    portfolio_volatility: float
    volatility_scale: float
    target_slots: int
    diagnostics: dict[str, float | str] = field(default_factory=dict)

    @property
    def slot_count(self) -> int:
        return len(self.slots)

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(slot.symbol for slot in self.slots)

    @property
    def cash_weight(self) -> float:
        return self.sgov_weight

    @property
    def catalyst_weights(self) -> dict[str, float]:
        """Catalyst-only weights (SGOV is deliberately excluded)."""
        return dict(self.weights)

    @property
    def all_weights(self) -> dict[str, float]:
        """Full book view including the SGOV residual (``0.0`` when full)."""
        weights = dict(self.weights)
        weights[self.sgov_symbol] = self.sgov_weight
        return weights

    def weight_for(self, symbol: str) -> float:
        key = str(symbol).strip().upper()
        if key == self.sgov_symbol:
            return self.sgov_weight
        return float(self.weights.get(key, 0.0))

    def notional_for(self, symbol: str) -> float:
        return self.equity * self.weight_for(symbol)

    def as_dict(self) -> dict[str, Any]:
        return {
            "equity": self.equity,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "slots": [
                {
                    "symbol": slot.symbol,
                    "weight": slot.weight,
                    "expected_return": slot.expected_return,
                    "expected_volatility": slot.expected_volatility,
                    "intel_score": slot.intel_score,
                    "catalyst_type": slot.catalyst_type,
                }
                for slot in self.slots
            ],
            "weights": dict(self.weights),
            "sgov_symbol": self.sgov_symbol,
            "sgov_weight": self.sgov_weight,
            "sgov_notional": self.sgov_notional,
            "gross_weight": self.gross_weight,
            "portfolio_volatility": self.portfolio_volatility,
            "volatility_scale": self.volatility_scale,
            "target_slots": self.target_slots,
            "diagnostics": dict(self.diagnostics),
        }


def _catalyst_number(
    value: object,
    name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if positive and number <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if nonnegative and number < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return number


def _catalyst_get(obj: object, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _catalyst_features(
    candidate: object,
    intel_features: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, float | None]:
    symbol = _catalyst_get(candidate, "symbol", "ticker", default=None)
    symbol_key = symbol.strip().upper() if isinstance(symbol, str) else None
    containers: list[Mapping[str, Any]] = []
    if intel_features is not None:
        if not isinstance(intel_features, Mapping):
            raise ValueError("intel_features must be a symbol -> feature mapping")
        for key in (
            symbol,
            symbol_key,
            symbol.lower() if isinstance(symbol, str) else None,
        ):
            if key is not None and key in intel_features:
                value = intel_features[key]
                if isinstance(value, Mapping):
                    containers.append(value)
                break
    for container in (
        _catalyst_get(candidate, "intel_features", "features", default=None),
        _catalyst_get(candidate, "metadata", default=None),
    ):
        if isinstance(container, Mapping):
            containers.append(container)
    if isinstance(candidate, Mapping):
        containers.append(candidate)

    def _feature(name: str) -> float | None:
        short = name.replace("intel:", "", 1)
        for container in containers:
            for key in (name, short):
                if key in container and container[key] is not None:
                    raw = container[key]
                    if isinstance(raw, bool) or not isinstance(
                        raw, numbers.Real
                    ):
                        raise ValueError(f"{name} must be a finite number")
                    number = float(raw)
                    if not math.isfinite(number):
                        raise ValueError(f"{name} must be finite")
                    return number
        direct = _catalyst_get(candidate, name, short, default=None)
        if direct is None:
            return None
        if isinstance(direct, bool) or not isinstance(direct, numbers.Real):
            raise ValueError(f"{name} must be a finite number")
        number = float(direct)
        if not math.isfinite(number):
            raise ValueError(f"{name} must be finite")
        return number

    return {
        "pead_gap_z": _feature("intel:pead_gap_z"),
        "insider_cluster_usd_pct_mcap": _feature(
            "intel:insider_cluster_usd_pct_mcap"
        ),
        "digest_signed_score": _feature("intel:digest_signed_score"),
        "s1_signed_conviction": _feature("intel:s1_signed_conviction"),
    }


def _catalyst_expected_returns(
    expected_returns: Mapping[str, Any] | pd.Series,
) -> dict[str, float]:
    if isinstance(expected_returns, pd.Series):
        items = expected_returns.to_dict().items()
    elif isinstance(expected_returns, Mapping):
        items = expected_returns.items()
    else:
        raise ValueError("expected_returns must be a Series or mapping")
    out: dict[str, float] = {}
    for key, value in items:
        symbol = str(key).strip().upper()
        if not symbol:
            raise ValueError("expected_returns contains an empty symbol")
        out[symbol] = _catalyst_number(
            value, f"expected_return[{symbol!r}]"
        )
    return out


def _cap_catalyst_weights(weights: np.ndarray, cap: float) -> np.ndarray:
    """Cap weights then redistribute residual to uncapped names deterministically."""
    capped = np.clip(weights.astype("float64"), 0.0, cap)
    for _ in range(16):
        total = float(capped.sum())
        residual = 1.0 - total
        if residual <= _EPS:
            break
        free = capped < cap - _EPS
        if not bool(free.any()):
            break
        free_mass = float(capped[free].sum())
        if free_mass <= _EPS:
            capped[free] = residual / float(free.sum())
        else:
            capped[free] = capped[free] + residual * (
                capped[free] / free_mass
            )
        capped = np.clip(capped, 0.0, cap)
    return capped


def allocate_offensive_catalysts(
    *,
    equity: object,
    candidates: object,
    expected_returns: Mapping[str, Any] | pd.Series,
    covariance: pd.DataFrame,
    intel_features: Mapping[str, Mapping[str, Any]] | None = None,
    as_of: datetime | None = None,
    sgov_symbol: str = CATALYST_SGOV_SYMBOL,
    max_symbol_weight: float = MAX_CATALYST_SYMBOL_WEIGHT,
    volatility_target_annual: float = VOLATILITY_TARGET_ANNUAL,
    max_pairwise_correlation: float = MAX_CATALYST_PAIRWISE_CORRELATION,
) -> OffensiveCatalystAllocation:
    """Concentrated Alpaca catalyst allocation (SPEC-W7-04 item 3).

    Selection ranks PIT catalyst candidates by the Dual-Horizon
    ``expected_return`` plus the signed Intel/System 1 features, rejects
    pairwise correlation above the ceiling using the ANNUALIZED covariance
    from :meth:`InterdayStrategist.estimate_covariance`, caps every symbol at
    ``0.25``, scales the book toward ``VOLATILITY_TARGET_ANNUAL = 0.25``, and
    gives SGOV ONLY ``max(0.0, 1.0 - sum(catalyst_weights))``.
    """
    capital = _catalyst_number(equity, "equity", positive=True)
    if as_of is not None:
        if not isinstance(as_of, datetime):
            raise ValueError("as_of must be a datetime or None")
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        as_of = as_of.astimezone(timezone.utc)
    if not isinstance(sgov_symbol, str) or not sgov_symbol.strip():
        raise ValueError("sgov_symbol must be a non-empty string")
    sgov_symbol = sgov_symbol.strip().upper()
    cap = _catalyst_number(
        max_symbol_weight, "max_symbol_weight", positive=True
    )
    cap = min(cap, MAX_CATALYST_SYMBOL_WEIGHT)
    vol_target = _catalyst_number(
        volatility_target_annual, "volatility_target_annual", positive=True
    )
    corr_ceiling = _catalyst_number(
        max_pairwise_correlation, "max_pairwise_correlation", positive=True
    )
    if corr_ceiling > 1.0:
        raise ValueError("max_pairwise_correlation must be <= 1.0")
    if not isinstance(covariance, pd.DataFrame) or covariance.empty:
        raise ValueError(
            "annualized covariance is required for catalyst sizing/correlation "
            "caps; pass estimate_covariance(...) output"
        )
    cov = covariance.copy().astype("float64")
    if not np.isfinite(cov.to_numpy()).all():
        raise ValueError("covariance contains non-finite values")

    if capital < OFFENSIVE_CATALYST_MIN_EQUITY:
        target_slots = 0
        slot_band = (0, 0)
    elif capital < OFFENSIVE_CATALYST_FULL_EQUITY:
        slot_band = OFFENSIVE_CATALYST_MID_SLOTS
        target_slots = slot_band[1]
    else:
        slot_band = OFFENSIVE_CATALYST_FULL_SLOTS
        target_slots = slot_band[1]

    mu = _catalyst_expected_returns(expected_returns)
    if candidates is None:
        raw_candidates: tuple[object, ...] = ()
    elif isinstance(candidates, Mapping):
        raw_candidates = (candidates,)
    elif isinstance(candidates, (str, bytes)):
        raise ValueError("candidates must be an iterable of mappings/objects")
    else:
        try:
            raw_candidates = tuple(candidates)  # type: ignore[arg-type]
        except TypeError as exc:
            raise ValueError("candidates must be iterable") from exc

    rejected: dict[str, int] = {}

    def _reject(reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1

    scored: list[dict[str, Any]] = []
    seen_symbols: set[str] = set()
    for candidate in raw_candidates:
        symbol_raw = _catalyst_get(candidate, "symbol", "ticker", default=None)
        if not isinstance(symbol_raw, str) or not symbol_raw.strip():
            _reject("invalid_symbol")
            continue
        symbol = symbol_raw.strip().upper()
        if symbol == sgov_symbol:
            _reject("sgov_residual_only")
            continue
        if symbol in seen_symbols:
            _reject("duplicate_symbol")
            continue
        seen_symbols.add(symbol)
        catalyst_type = _catalyst_get(
            candidate, "catalyst_type", "type", default=None
        )
        if catalyst_type not in ("form4_cluster", "pead", "material_8k"):
            _reject("unsupported_catalyst_type")
            continue
        if symbol not in mu:
            _reject("missing_expected_return")
            continue
        expected_return = mu[symbol]
        if expected_return <= 0.0:
            _reject("non_positive_expected_return")
            continue
        if symbol not in cov.index or symbol not in cov.columns:
            _reject("missing_covariance")
            continue
        variance = float(cov.loc[symbol, symbol])
        if not math.isfinite(variance) or variance <= 0.0:
            _reject("invalid_covariance")
            continue
        volatility = math.sqrt(variance)
        try:
            features = _catalyst_features(candidate, intel_features)
        except ValueError:
            _reject("invalid_signed_feature")
            continue
        pead = features["pead_gap_z"]
        insider = features["insider_cluster_usd_pct_mcap"]
        digest = features["digest_signed_score"]
        s1 = features["s1_signed_conviction"]
        if insider is not None and insider < 0.0:
            _reject("negative_insider_feature")
            continue
        if digest is not None and not -1.0 <= digest <= 1.0:
            _reject("invalid_digest_feature")
            continue
        if s1 is not None and not -1.0 <= s1 <= 1.0:
            _reject("invalid_s1_feature")
            continue

        if catalyst_type == "form4_cluster" and insider is None:
            _reject("missing_insider_feature")
            continue
        if catalyst_type == "pead" and pead is None:
            _reject("missing_pead_feature")
            continue
        if catalyst_type == "material_8k" and digest is None:
            _reject("missing_digest_feature")
            continue

        z_component = (
            0.30 * float(np.clip(pead / 3.0, -1.0, 1.0))
            if pead is not None
            else 0.0
        )
        insider_component = (
            0.30 * float(np.clip(insider / 0.005, 0.0, 1.0))
            if insider is not None
            else 0.0
        )
        digest_component = (
            0.20 * float(np.clip(digest, -1.0, 1.0))
            if digest is not None
            else 0.0
        )
        s1_component = (
            0.20 * float(np.clip(s1, -1.0, 1.0)) if s1 is not None else 0.0
        )
        intel_score = (
            z_component + insider_component + digest_component + s1_component
        )
        if not math.isfinite(intel_score) or intel_score <= 0.0:
            _reject("non_positive_intel_score")
            continue
        scored.append(
            {
                "symbol": symbol,
                "catalyst_type": catalyst_type,
                "expected_return": expected_return,
                "expected_volatility": volatility,
                "intel_score": intel_score,
                # Dual-Horizon expected return is the primary ranker; signed
                # Intel/System 1 conviction breaks ties and filters negatives.
                "rank_score": expected_return + 0.01 * intel_score,
            }
        )

    scored.sort(key=lambda item: (-item["rank_score"], item["symbol"]))
    selected: list[dict[str, Any]] = []
    correlation_rejections = 0
    for item in scored:
        if len(selected) >= target_slots:
            break
        symbol = item["symbol"]
        vol = item["expected_volatility"]
        correlated = False
        for existing in selected:
            other = existing["symbol"]
            if other not in cov.index or other not in cov.columns:
                correlated = True
                break
            covariance_value = float(cov.loc[symbol, other])
            denominator = vol * existing["expected_volatility"]
            if denominator <= _EPS or not math.isfinite(covariance_value):
                correlated = True
                break
            correlation = covariance_value / denominator
            if not math.isfinite(correlation):
                correlated = True
                break
            if abs(correlation) > corr_ceiling + 1e-12:
                correlated = True
                break
        if correlated:
            correlation_rejections += 1
            _reject("pairwise_correlation_cap")
            continue
        selected.append(item)

    if not selected:
        return OffensiveCatalystAllocation(
            equity=capital,
            as_of=as_of,
            slots=(),
            weights={},
            sgov_symbol=sgov_symbol,
            sgov_weight=1.0,
            sgov_notional=capital,
            gross_weight=0.0,
            portfolio_volatility=0.0,
            volatility_scale=0.0,
            target_slots=target_slots,
            diagnostics={
                "slot_band_min": float(slot_band[0]),
                "slot_band_max": float(slot_band[1]),
                "target_slots": float(target_slots),
                "selected_slots": 0.0,
                "rejected_candidates": float(sum(rejected.values())),
                "rejected_by_reason": ",".join(
                    f"{key}:{rejected[key]}" for key in sorted(rejected)
                ),
                "correlation_rejections": float(correlation_rejections),
                "max_symbol_weight": float(cap),
                "volatility_target_annual": float(vol_target),
                "max_pairwise_correlation": float(corr_ceiling),
            },
        )

    symbols = [item["symbol"] for item in selected]
    vols = np.array(
        [item["expected_volatility"] for item in selected], dtype="float64"
    )
    inverse_vol = 1.0 / np.clip(vols, _EPS, None)
    weights = inverse_vol / float(inverse_vol.sum())
    weights = _cap_catalyst_weights(weights, cap)

    sub_cov = cov.loc[symbols, symbols].to_numpy(dtype="float64")
    portfolio_variance = float(weights @ sub_cov @ weights)
    if not math.isfinite(portfolio_variance) or portfolio_variance <= _EPS:
        raise ValueError("selected catalyst covariance has no usable variance")
    portfolio_volatility = math.sqrt(portfolio_variance)
    scale = min(1.0, vol_target / portfolio_volatility)
    weights = weights * scale

    total = float(weights.sum())
    if total > 1.0 + 1e-9:
        weights = weights / total
        total = 1.0
    residual = 1.0 - total
    if 0.0 < residual <= 1e-9:
        room = cap - weights
        index = int(np.argmax(room))
        if room[index] + 1e-12 >= residual:
            weights[index] += residual
            total = float(weights.sum())
            residual = 1.0 - total
    if residual < 0.0 and residual > -1e-9:
        residual = 0.0
    sgov_weight = max(0.0, residual) if total < 1.0 + 1e-9 else 0.0

    slot_allocations: list[CatalystSlotAllocation] = []
    weight_map: dict[str, float] = {}
    for item, weight in zip(selected, weights):
        value = float(weight)
        if value <= 0.0:
            continue
        slot_allocations.append(
            CatalystSlotAllocation(
                symbol=item["symbol"],
                weight=value,
                expected_return=float(item["expected_return"]),
                expected_volatility=float(item["expected_volatility"]),
                intel_score=float(item["intel_score"]),
                catalyst_type=str(item["catalyst_type"]),
            )
        )
        weight_map[item["symbol"]] = value
    gross_weight = float(sum(weight_map.values()))
    if gross_weight > 1.0 + 1e-9:
        raise ValueError("catalyst weights exceed 100% of equity")
    sgov_weight = max(0.0, 1.0 - gross_weight)
    if sgov_weight <= 1e-9:
        sgov_weight = 0.0

    return OffensiveCatalystAllocation(
        equity=capital,
        as_of=as_of,
        slots=tuple(slot_allocations),
        weights=weight_map,
        sgov_symbol=sgov_symbol,
        sgov_weight=float(sgov_weight),
        sgov_notional=float(capital * sgov_weight),
        gross_weight=gross_weight,
        portfolio_volatility=float(portfolio_volatility * scale),
        volatility_scale=float(scale),
        target_slots=target_slots,
        diagnostics={
            "slot_band_min": float(slot_band[0]),
            "slot_band_max": float(slot_band[1]),
            "target_slots": float(target_slots),
            "selected_slots": float(len(slot_allocations)),
            "rejected_candidates": float(sum(rejected.values())),
            "rejected_by_reason": ",".join(
                f"{key}:{rejected[key]}" for key in sorted(rejected)
            ),
            "correlation_rejections": float(correlation_rejections),
            "max_symbol_weight": float(cap),
            "volatility_target_annual": float(vol_target),
            "volatility_scale": float(scale),
            "portfolio_volatility": float(portfolio_volatility * scale),
            "max_pairwise_correlation": float(corr_ceiling),
            "sgov_weight": float(sgov_weight),
            "gross_weight": gross_weight,
        },
    )


class InterdayStrategist:
    """Daily portfolio construction layer (see Architecture Module C)."""

    def __init__(
        self,
        *,
        config: StrategistConfig,
        feature_store: FeatureStoreLike,
        model_registry: ModelRegistryLike | None = None,
        state_path: str = "models/strategist_state.json",
        allow_model_fallback: bool | None = None,
    ) -> None:
        # No broker access belongs in this class.
        self.config = config
        self.feature_store = feature_store
        self.model_registry = model_registry
        self.state_path = state_path

        # SPEC-W1-06 I7: read once at construction, default False, loud when on.
        self.allow_model_fallback = resolve_allow_model_fallback(
            allow_model_fallback, config
        )

        # Telemetry (SPEC-W1-06 I6): process-lifetime counters, never reset by a
        # successful run, so an operator can detect a model that failed earlier.
        # `model_artifact_errors` is the audited name from the spec; both counters
        # track the same expected_return dispatch failures.
        self.model_artifact_errors: int = 0
        self.model_failure_count: int = 0
        # Diagnostic provenance of the most recent expected-return computation.
        self.last_expected_return_source: str = (
            "deterministic_momentum" if model_registry is None else "registry_pending"
        )

        if self.allow_model_fallback:
            message = (
                "[strategist] WARNING: ALLOW_MODEL_FALLBACK=true -- an unavailable "
                "or failing expected_return model will be replaced by the "
                "deterministic momentum estimate. This is NOT the production "
                "contract (SPEC-W1-06 I7): entries may be sized off a model that "
                "is not the registered model. Unset ALLOW_MODEL_FALLBACK to fail "
                "closed."
            )
            print(message)
            _LOGGER.warning(message)

    # -- top-level entrypoint ------------------------------------------------

    def generate_allocation(
        self, *, as_of: datetime, raise_on_model_error: bool = False
    ) -> AllocationMatrix:
        """Generate the daily target allocation matrix for `as_of`.

        Fail-closed model dispatch (SPEC-W1-06): when a registry is configured and
        the `expected_return` model fails, every row carries `expected_return=NaN`
        so the tactical edge gate refuses entries, and the failure is counted +
        logged. Pass `raise_on_model_error=True` (live startup / ops tooling) to
        turn that into a hard `ModelArtifactError` instead of a NaN matrix.
        """
        cfg = self.config
        universe = tuple(dict.fromkeys(cfg.core_universe + cfg.hedge_universe))

        snapshot = self.feature_store.build_interday_snapshot(
            universe=universe,
            as_of=as_of,
            news_tau=timedelta(days=cfg.news_tau_days),
        )

        # SPEC-W3-10: deterministic Intel v2 diagnostics (I1 neutral
        # treatment). Custom test doubles may expose a ``snapshot.frame``
        # without any ``intel:*`` columns -- degrade to "unknown" (never
        # fabricate values) and log neutrally.
        intel_frame = getattr(snapshot, "frame", None)
        intel_present_fields: list[str] = []
        intel_missing_fields: list[str] = []
        intel_numeric: dict[str, float | None] = {
            "intel_entity_precision_mean": None,
            "intel_novelty_weighted_count_sum": None,
            "intel_material_8k_count_5d_sum": None,
            "intel_insider_cluster_score_14d_sum": None,
            "intel_gpr_shock_z": None,
            "intel_gdelt_shock_intensity": None,
            "intel_causal_horizon_mode": None,
        }
        if not isinstance(intel_frame, pd.DataFrame) or intel_frame.empty:
            _LOGGER.info(
                "[strategist] intel features unavailable (empty/no frame); "
                "neutral treatment with intel diagnostics 'unknown'"
            )
            intel_missing_fields = list(_INTEL_FEATURE_FIELDS)
        else:
            for intel_field in _INTEL_FEATURE_FIELDS:
                if intel_field not in intel_frame.columns:
                    intel_missing_fields.append(intel_field)
                    continue
                series = intel_frame[intel_field]
                # The snapshot fills absent cells with 0.0, so "present"
                # means at least one row is NOT flagged ``<field>_missing``.
                indicator = f"{intel_field}_missing"
                if indicator in intel_frame.columns:
                    column_present = bool(
                        (intel_frame[indicator] == 0.0).any()
                        and series.notna().any()
                    )
                else:
                    column_present = bool(series.notna().any())
                if column_present:
                    intel_present_fields.append(intel_field)
                else:
                    intel_missing_fields.append(intel_field)
            if not any(
                f in intel_frame.columns for f in _INTEL_FEATURE_FIELDS
            ):
                _LOGGER.info(
                    "[strategist] intel features absent from snapshot "
                    "(no intel:* columns); neutral diagnostics 'unknown'"
                )

            def _present_values(column: str) -> pd.Series | None:
                if column not in intel_frame.columns:
                    return None
                values = pd.to_numeric(intel_frame[column], errors="coerce")
                # Exclude rows the snapshot itself flagged missing: their
                # stored cell is a 0.0 fill, not a measurement.
                indicator = f"{column}_missing"
                if indicator in intel_frame.columns:
                    values = values.where(intel_frame[indicator] == 0.0)
                return values if values.notna().any() else None

            def _mean_of(column: str) -> float | None:
                values = _present_values(column)
                return float(values.mean()) if values is not None else None

            def _sum_of(column: str) -> float | None:
                values = _present_values(column)
                return float(values.sum()) if values is not None else None

            intel_numeric["intel_entity_precision_mean"] = _mean_of(
                "intel:entity_precision"
            )
            intel_numeric["intel_novelty_weighted_count_sum"] = _sum_of(
                "intel:novelty_weighted_count"
            )
            intel_numeric["intel_material_8k_count_5d_sum"] = _sum_of(
                "intel:material_8k_count_5d"
            )
            intel_numeric["intel_insider_cluster_score_14d_sum"] = _sum_of(
                "intel:insider_cluster_score_14d"
            )
            intel_numeric["intel_gpr_shock_z"] = _mean_of("intel:gpr_shock_z")
            intel_numeric["intel_gdelt_shock_intensity"] = _mean_of(
                "intel:gdelt_shock_intensity"
            )
            intel_numeric["intel_causal_horizon_mode"] = _mean_of(
                "intel:causal_horizon_mode"
            )

        mu = self.predict_expected_returns(
            snapshot.frame, strict=raise_on_model_error
        )
        regime = self.predict_regime(snapshot.frame)

        returns = self._load_return_panel(universe, as_of)
        covariance = self.estimate_covariance(
            returns,
            halflife_days=cfg.covariance_halflife_days,
            shrinkage=cfg.covariance_shrinkage,
        )

        core_in_cov = [s for s in cfg.core_universe if s in covariance.index]
        prev_weights = self._load_previous_weights()
        core_weights = self.optimize_core_portfolio(
            expected_returns=mu.reindex(core_in_cov).fillna(0.0),
            covariance=covariance.loc[core_in_cov, core_in_cov]
            if core_in_cov
            else pd.DataFrame(),
            previous_weights=prev_weights,
        )

        hedge_weights = self.compute_portfolio_hedge_overlay(
            core_weights=core_weights, covariance=covariance
        )

        combined = core_weights.add(hedge_weights, fill_value=0.0)
        combined = self.enforce_portfolio_constraints(combined, covariance, regime)

        rows = self.build_target_rows(
            combined,
            mu,
            covariance,
            regime,
            hedge_weights,
            as_of=snapshot.as_of,
        )

        # Include zero-weight rows for previously active hedges no longer needed
        # so the executor can exit them (orphaned-hedge fix).
        prev_hedges = self._load_previous_active_hedges()
        for hedge in prev_hedges:
            if hedge not in rows or abs(rows[hedge].target_weight) <= _EPS:
                if hedge not in combined or abs(float(combined.get(hedge, 0.0))) <= _EPS:
                    rows[hedge] = TargetAllocation(
                        symbol=hedge,
                        target_weight=0.0,
                        min_weight=0.0,
                        max_weight=0.0,
                        direction_bias="flat",
                        volatility_ceiling=cfg.volatility_target,
                        rebalance_priority=1.0,
                        horizon_days=cfg.horizon_days,
                        as_of=snapshot.as_of,
                        hedge_for=None,
                        hedge_ratio=None,
                    )

        # Macro rate/credit guard (FBOT-03(c), SPEC-W2-03). Evaluation happens
        # only when a guarded instrument is actually present: the gate uses
        # PIT macro records and is intentionally not run for metals/equities.
        # A stale/missing macro state blocks EVERY guarded symbol (fail closed).
        rate_guard_state = None
        guard_symbols = {
            str(symbol).strip().upper()
            for symbol in getattr(config, "RATE_GUARD_SYMBOLS", ())
        }
        if (
            bool(getattr(config, "RATE_GUARD_ENABLED", False))
            and guard_symbols
            and any(str(symbol).strip().upper() in guard_symbols for symbol in rows)
        ):
            rate_guard_state = evaluate_rate_guard(
                self.feature_store,
                as_of=snapshot.as_of,
                now=snapshot.as_of,
            )
            rows = apply_rate_guard(rows, rate_guard_state)
            # Persist the GUARDED desired weights below: a blocked instrument's
            # desired weight is 0, so next run's turnover/hedge lifecycle must
            # not believe the pre-guard exposure still exists.
            for guarded_symbol, guarded_row in rows.items():
                if guarded_symbol in combined.index:
                    combined[guarded_symbol] = guarded_row.target_weight

        diagnostics: dict[str, float | str] = {
            "n_core": float(int((core_weights.abs() > _EPS).sum())),
            "n_hedge": float(int((hedge_weights.abs() > _EPS).sum())),
            # Gross/net are measured AFTER the guard zeroes blocked rows so the
            # replay report describes the risk the executor will actually see.
            "gross_exposure": float(sum(abs(r.target_weight) for r in rows.values())),
            "net_exposure": float(sum(r.target_weight for r in rows.values())),
            "horizon_days": float(cfg.horizon_days),
            "expected_return_source": self.last_expected_return_source,
            "model_artifact_errors": float(self.model_artifact_errors),
            "allow_model_fallback": "true" if self.allow_model_fallback else "false",
            "intel_missing_fields": ",".join(intel_missing_fields),
            "intel_present_fields": ",".join(intel_present_fields),
            "intel_entity_precision_mean": _diagnostic_number(
                intel_numeric["intel_entity_precision_mean"]
            ),
            "intel_novelty_weighted_count_sum": _diagnostic_number(
                intel_numeric["intel_novelty_weighted_count_sum"]
            ),
            "intel_material_8k_count_5d_sum": _diagnostic_number(
                intel_numeric["intel_material_8k_count_5d_sum"]
            ),
            "intel_insider_cluster_score_14d_sum": _diagnostic_number(
                intel_numeric["intel_insider_cluster_score_14d_sum"]
            ),
            "intel_gpr_shock_z": _diagnostic_number(
                intel_numeric["intel_gpr_shock_z"]
            ),
            "intel_gdelt_shock_intensity": _diagnostic_number(
                intel_numeric["intel_gdelt_shock_intensity"]
            ),
            "intel_causal_horizon_mode": _diagnostic_number(
                intel_numeric["intel_causal_horizon_mode"]
            ),
        }
        if rate_guard_state is not None:
            diagnostics.update(
                {
                    "rate_guard_regime": rate_guard_state.regime.value,
                    "rate_guard_stale": (
                        "true" if rate_guard_state.stale else "false"
                    ),
                    "rate_guard_blocked_symbols": ",".join(
                        rate_guard_state.blocked_symbols
                    ),
                    "rate_guard_slope_2s10s_bps": _diagnostic_number(
                        rate_guard_state.slope_2s10s_bps
                    ),
                    "rate_guard_real_yield_change_20d_bps": _diagnostic_number(
                        rate_guard_state.real_yield_change_20d_bps
                    ),
                    "rate_guard_hy_oas_bps": _diagnostic_number(
                        rate_guard_state.hy_oas_bps
                    ),
                    "rate_guard_hy_oas_change_20d_bps": _diagnostic_number(
                        rate_guard_state.hy_oas_change_20d_bps
                    ),
                }
            )

        matrix = AllocationMatrix(
            as_of=snapshot.as_of,
            rows=rows,
            covariance_version=self._covariance_version(covariance),
            feature_snapshot_id=snapshot.lineage.get("as_of", ""),
            regime=regime,
            diagnostics=diagnostics,
        )

        # Persist state for turnover smoothing + hedge lifecycle next run.
        active_hedges = [
            s
            for s in cfg.hedge_universe
            if s in combined and abs(float(combined[s])) > _EPS
        ]
        self._save_state(combined, active_hedges)
        return matrix

    def allocate_offensive_catalysts(
        self,
        *,
        equity: object,
        candidates: object,
        expected_returns: Mapping[str, Any] | pd.Series,
        covariance: pd.DataFrame | None = None,
        intel_features: Mapping[str, Mapping[str, Any]] | None = None,
        as_of: datetime | None = None,
        sgov_symbol: str = CATALYST_SGOV_SYMBOL,
        max_symbol_weight: float = MAX_CATALYST_SYMBOL_WEIGHT,
        volatility_target_annual: float = VOLATILITY_TARGET_ANNUAL,
        max_pairwise_correlation: float = MAX_CATALYST_PAIRWISE_CORRELATION,
    ) -> OffensiveCatalystAllocation:
        """Opt-in offensive catalyst book; the default matrix path is untouched.

        When ``covariance`` is omitted, the annualized estimate is computed
        from the feature store's return panel with this strategist's configured
        covariance halflife/shrinkage (SPEC-W7-01 ``estimate_covariance``).
        """
        if covariance is None:
            if as_of is None:
                raise ValueError(
                    "as_of is required when covariance is omitted (returns must "
                    "be loaded PIT)"
                )
            symbols: list[str] = []
            raw_candidates = (
                (candidates,) if isinstance(candidates, Mapping) else tuple(candidates or ())
            )
            for candidate in raw_candidates:
                symbol = _catalyst_get(
                    candidate, "symbol", "ticker", default=None
                )
                if isinstance(symbol, str) and symbol.strip():
                    key = symbol.strip().upper()
                    if key not in symbols:
                        symbols.append(key)
            returns = self._load_return_panel(tuple(symbols), as_of)
            covariance = self.estimate_covariance(
                returns,
                halflife_days=self.config.covariance_halflife_days,
                shrinkage=self.config.covariance_shrinkage,
            )
        return allocate_offensive_catalysts(
            equity=equity,
            candidates=candidates,
            expected_returns=expected_returns,
            covariance=covariance,
            intel_features=intel_features,
            as_of=as_of,
            sgov_symbol=sgov_symbol,
            max_symbol_weight=max_symbol_weight,
            volatility_target_annual=volatility_target_annual,
            max_pairwise_correlation=max_pairwise_correlation,
        )

    def evaluate_catalyst_exit(self, **kwargs: Any) -> Any:
        """Delegate the reduce-only catalyst exit ladder (opt-in path)."""
        return _evaluate_catalyst_exit(**kwargs)

    # -- expected returns / regime ------------------------------------------

    def predict_expected_returns(
        self, features: pd.DataFrame, *, strict: bool = False
    ) -> pd.Series:
        """Horizon-consistent expected return per symbol (fail-closed dispatch).

        With `strict=False` (default, used by `generate_allocation`) a model
        failure yields an all-`NaN` Series: the matrix still gets built, but every
        row is unusable as an entry signal, so the tactical edge gate refuses
        entries instead of trading a substitute model (SPEC-W1-06 I6).

        With `strict=True` the `ModelArtifactError` propagates, which is what live
        startup and ops tooling should use when they would rather abort.
        """
        try:
            return self._expected_returns(features)
        except ModelArtifactError:
            if strict:
                raise
            self.last_expected_return_source = "fail_closed_nan"
            return _nan_return_series(features.index)

    def _expected_returns(self, features: pd.DataFrame) -> pd.Series:
        """Compute expected returns, raising `ModelArtifactError` on model failure.

        Never degrades to momentum when a registry is configured unless
        `ALLOW_MODEL_FALLBACK=true` was explicitly enabled (SPEC-W1-06 D2).
        """
        if features.empty:
            return pd.Series(dtype="float64")

        if self.model_registry is None:
            # Deterministic path is legal ONLY without a registry (offline /
            # unit-test / legacy construction).
            self.last_expected_return_source = "deterministic_momentum"
            raw = self._momentum_expected_returns(features)
        else:
            raw = self._predict_from_registry(features)

        return self._finalize_expected_returns(raw, features)

    def _momentum_expected_returns(self, features: pd.DataFrame) -> pd.Series:
        """Deterministic risk-adjusted medium-horizon momentum estimate."""
        ret_63 = features.get("ret_63", pd.Series(0.0, index=features.index))
        ret_252 = features.get("ret_252", pd.Series(0.0, index=features.index))
        return 0.6 * ret_63.fillna(0.0) + 0.4 * ret_252.fillna(0.0)

    def _predict_from_registry(self, features: pd.DataFrame) -> pd.Series:
        """Call the `expected_return` role and fail closed on any defect.

        Every failure mode -- import/load error, corrupt booster, wrong feature
        schema, empty or entirely non-finite output -- increments
        `model_artifact_errors` + `model_failure_count` and raises
        `ModelArtifactError`, unless `allow_model_fallback` was explicitly
        enabled, in which case momentum is substituted behind a loud warning.
        """
        try:
            predicted = self.model_registry.predict("expected_return", features)
            raw = self._coerce_prediction(predicted, features)
            finite = np.isfinite(raw.to_numpy(dtype="float64"))
            if not finite.any():
                raise ModelArtifactError(
                    "expected_return model produced no finite prediction for "
                    f"{len(features)} symbols (all NaN/inf)."
                )
        except Exception as exc:  # noqa: BLE001 -- every failure is fail-closed
            self._record_model_failure(exc)
            if not self.allow_model_fallback:
                raise ModelArtifactError(
                    "expected_return model failed while a model registry is "
                    f"configured and ALLOW_MODEL_FALLBACK is false: {exc}. "
                    "Refusing to substitute the deterministic momentum estimate; "
                    "entries are blocked until the registry is repaired "
                    "(SPEC-W1-06 D2/I6)."
                ) from exc
            message = (
                "[strategist] WARNING: ALLOW_MODEL_FALLBACK=true -- substituting "
                f"the deterministic momentum estimate after model failure: {exc}"
            )
            print(message)
            _LOGGER.warning(message)
            self.last_expected_return_source = "fallback_momentum"
            return self._momentum_expected_returns(features)

        if not bool(finite.all()):
            message = (
                "[strategist] WARNING: expected_return model returned "
                f"{int((~finite).sum())}/{len(finite)} non-finite values; those "
                "rows will carry no usable edge and are blocked at the edge gate."
            )
            print(message)
            _LOGGER.warning(message)
        self.last_expected_return_source = "registry"
        return raw

    @staticmethod
    def _coerce_prediction(predicted: object, features: pd.DataFrame) -> pd.Series:
        """Normalize a registry prediction to a float Series indexed by `features`."""
        if isinstance(predicted, pd.Series):
            raw = predicted.astype("float64")
            if not raw.index.equals(features.index):
                raw = raw.reindex(features.index)
            return raw
        values = np.asarray(predicted, dtype="float64")
        if values.shape != (len(features),):
            raise ModelArtifactError(
                "expected_return model returned a prediction vector of shape "
                f"{values.shape}, expected ({len(features)},)."
            )
        return pd.Series(values, index=features.index, dtype="float64")

    def _record_model_failure(self, exc: BaseException) -> None:
        """Count + log a model dispatch failure (SPEC-W1-06 I6 telemetry)."""
        self.model_artifact_errors += 1
        self.model_failure_count += 1
        message = f"[strategist] ERROR: expected_return model failed: {exc}"
        print(message)
        _LOGGER.error(message)

    @staticmethod
    def _finalize_expected_returns(
        raw: pd.Series, features: pd.DataFrame
    ) -> pd.Series:
        """Clip outliers and apply liquidity/staleness penalties."""
        raw = raw.astype("float64")
        # Clip extreme values to robust percentile bounds.
        if raw.notna().sum() >= 5:
            lo, hi = raw.quantile(0.05), raw.quantile(0.95)
            raw = raw.clip(lo, hi)

        # Liquidity / staleness penalties from missing indicators.
        # SPEC-W3-10 (I1/I5): intel missing indicators are exempt so missing
        # intel receives strictly neutral treatment and Wave 2's
        # expected_return semantics do NOT change in this wave.
        stale_penalty = pd.Series(0.0, index=features.index)
        for col in features.columns:
            if col.endswith("_missing") and not col.startswith("intel:"):
                stale_penalty = stale_penalty + features[col].fillna(0.0) * 1e-4
        return (raw - stale_penalty).fillna(0.0)

    def predict_regime(self, features: pd.DataFrame) -> str:
        """Coarse macro regime label; deterministic by contract.

        `DETERMINISTIC_ROLE_CONTRACT` pins this role to `_classify_regime(features)`.
        A registry `regime` artifact is an advisory override only: it is ignored
        when absent, when it raises, or when it emits a label outside the known
        regime vocabulary, so exposure tightening can never be lost because a
        classifier is missing or misconfigured.
        """
        deterministic = self._classify_regime(features)
        if self.model_registry is None:
            return deterministic
        try:
            pred = self.model_registry.predict("regime", features)
            if len(pred) > 0:
                label = str(pred.iloc[0])
                if label in _KNOWN_REGIMES:
                    return label
                message = (
                    f"[strategist] WARNING: regime model returned unknown label "
                    f"{label!r}; using deterministic regime {deterministic!r}."
                )
                print(message)
                _LOGGER.warning(message)
        except Exception as exc:  # noqa: BLE001 -- regime is deterministic-first
            message = (
                "[strategist] WARNING: regime model unavailable "
                f"({exc}); using deterministic regime {deterministic!r}."
            )
            print(message)
            _LOGGER.warning(message)
        return deterministic

    def _classify_regime(self, features: pd.DataFrame) -> str:
        """Deterministic regime ladder (the `regime` role contract).

        Strictest first:
            crisis            -- deep drawdown
            liquidity_stress  -- elevated realized volatility
            inflation_shock   -- CPI YoY at/above shock level AND still rising
            growth_slowdown   -- material drawdown OR inverted yield curve
            risk_on           -- otherwise

        Macro columns (cpi_yoy, cpi_yoy_chg_3m, curve_10y_2y) are optional:
        when absent the classifier degrades to the legacy vol/drawdown rules.
        """
        if features.empty:
            return "risk_on"

        # SPEC-W7-01 item 6: the equity regime is classified from EQUITY rows
        # only. A crypto symbol (``BTC/USD``) carries 3-5x the equity vol, so
        # averaging it into ``vol_63``/``drawdown_252`` let a crypto drawdown
        # falsely trigger the EQUITY ``liquidity_stress``/``crisis`` ladder.
        equity_features = features
        if any("/" in str(idx) for idx in features.index):
            mask = [("/" not in str(idx)) for idx in features.index]
            if not any(mask):
                # No equity evidence at all -> no equity crisis can be claimed.
                return "risk_on"
            equity_features = features.loc[mask]

        def _avg(col: str) -> float:
            series = equity_features.get(col)
            if series is None or series.empty:
                return float("nan")
            return float(series.mean())

        avg_vol = _avg("vol_63")
        avg_dd = _avg("drawdown_252")
        cpi_yoy = _avg("cpi_yoy")
        cpi_chg = _avg("cpi_yoy_chg_3m")
        slope = _avg("curve_10y_2y")

        if np.isnan(avg_vol) and np.isnan(avg_dd):
            return "risk_on"

        # 1) crisis (unchanged legacy threshold).
        if not np.isnan(avg_dd) and avg_dd <= -0.20:
            return "crisis"
        # 2) liquidity stress (unchanged legacy threshold).
        if not np.isnan(avg_vol) and avg_vol >= 0.35:
            return "liquidity_stress"
        # 3) inflation shock: hot AND accelerating CPI.
        if (
            not np.isnan(cpi_yoy)
            and cpi_yoy >= config.REGIME_CPI_YOY_SHOCK_LEVEL
            and not np.isnan(cpi_chg)
            and cpi_chg >= config.REGIME_CPI_YOY_RISE_3M
        ):
            return "inflation_shock"
        # 4) growth slowdown: legacy drawdown rule + inverted-curve signal.
        if not np.isnan(avg_dd) and avg_dd <= -0.10:
            return "growth_slowdown"
        if not np.isnan(slope) and slope < config.REGIME_INVERTED_CURVE_SLOPE:
            return "growth_slowdown"
        return "risk_on"

    # -- covariance ----------------------------------------------------------

    def estimate_covariance(
        self,
        returns: pd.DataFrame,
        *,
        halflife_days: int,
        shrinkage: float,
        annualization_factor: float = 252.0,
    ) -> pd.DataFrame:
        """Estimate an annualized EWMA + shrinkage + PSD-floored covariance.

        SPEC-W7-01 item 5: ``returns`` are DAILY. The daily covariance is
        scaled by ``annualization_factor`` ONCE, before shrinkage/PSD so
        ``sqrt(w' Sigma w)`` and ``TargetAllocation.expected_volatility`` are
        annualized and directly comparable to ``VOLATILITY_TARGET_ANNUAL``.
        A 1%-daily-vol asset therefore reports ~15.87% annualized, not 1%.
        """
        if returns is None or returns.empty:
            return pd.DataFrame()
        returns = returns.sort_index().dropna(how="all").dropna(axis=1, how="all")
        cols = list(returns.columns)
        if not cols:
            return pd.DataFrame()

        x = returns.fillna(0.0).to_numpy(dtype="float64")
        n_obs = x.shape[0]
        if n_obs < 2:
            # Not enough data -> tiny diagonal so downstream math stays stable.
            floor = max(self.config.covariance_eigen_floor, 1e-8)
            return pd.DataFrame(np.eye(len(cols)) * floor, index=cols, columns=cols)

        lam = 0.5 ** (1.0 / max(halflife_days, 1))
        weights = lam ** np.arange(n_obs - 1, -1, -1)
        weights = weights / weights.sum()

        mean = np.average(x, axis=0, weights=weights)
        centered = x - mean
        ewma_cov = (centered * weights[:, None]).T @ centered

        # Daily -> annual, exactly once, BEFORE shrinkage/PSD so every
        # downstream consumer (vol targeting, hedge math, row volatility) sees
        # the same annualized units as ``volatility_target``.
        try:
            factor = float(annualization_factor)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"annualization_factor must be a positive number, got "
                f"{annualization_factor!r}."
            ) from exc
        if not np.isfinite(factor) or factor <= 0.0:
            raise ValueError(
                f"annualization_factor must be a positive finite number, got "
                f"{annualization_factor!r}."
            )
        ewma_cov = ewma_cov * factor

        diag_cov = np.diag(np.diag(ewma_cov))
        sigma = (1.0 - shrinkage) * ewma_cov + shrinkage * diag_cov
        sigma = _psd_floor(sigma, self.config.covariance_eigen_floor)
        return pd.DataFrame(sigma, index=cols, columns=cols)

    # -- hedge math ----------------------------------------------------------

    def compute_pair_hedge_ratio(
        self,
        *,
        target_symbol: str,
        hedge_symbol: str,
        covariance: pd.DataFrame,
    ) -> float:
        """h* = -Cov(target, hedge) / Var(hedge). Returns 0 if hedge var ~ 0."""
        if target_symbol not in covariance.index or hedge_symbol not in covariance.index:
            return 0.0
        var_hedge = float(covariance.loc[hedge_symbol, hedge_symbol])
        if var_hedge <= _EPS:
            return 0.0
        cov_th = float(covariance.loc[target_symbol, hedge_symbol])
        return -cov_th / var_hedge

    def compute_portfolio_hedge_overlay(
        self,
        *,
        core_weights: pd.Series,
        covariance: pd.DataFrame,
    ) -> pd.Series:
        """Compute a minimum-variance multi-instrument hedge overlay."""
        cfg = self.config
        zeros = pd.Series(0.0, index=list(cfg.hedge_universe), dtype="float64")
        # SPEC-W7-01 item 6 / SPEC-W2-01: the inverse-ETF overlay is RETIRED
        # behind an explicit operator flag. With it off, the overlay is
        # unreachable: return a zero overlay before any covariance math, so no
        # caller can accidentally re-arm daily-reset inverse ETFs.
        if not bool(getattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)):
            return zeros
        if covariance.empty or core_weights is None or core_weights.empty:
            return zeros

        core = core_weights[core_weights.abs() > _EPS]
        core = core[[s for s in core.index if s in covariance.index]]
        hedges = [h for h in cfg.hedge_universe if h in covariance.index]
        if core.empty or not hedges:
            return zeros

        sigma_hh = covariance.loc[hedges, hedges].to_numpy(dtype="float64")
        sigma_hc = covariance.loc[hedges, core.index].to_numpy(dtype="float64")
        sigma_cc = covariance.loc[core.index, core.index].to_numpy(dtype="float64")
        w_c = core.to_numpy(dtype="float64")

        sigma_hh_inv = np.linalg.pinv(_psd_floor(sigma_hh, cfg.covariance_eigen_floor))
        h_raw = -sigma_hh_inv @ sigma_hc @ w_c

        # Soft-threshold decay/carry penalty for sparsity.
        lam_decay = cfg.hedge_decay_penalty_bps / 10000.0
        h = np.zeros_like(h_raw)
        for j in range(len(h_raw)):
            var_jj = max(sigma_hh[j, j], _EPS)
            penalty = lam_decay * 1.0 / (2.0 * var_jj)
            magnitude = max(0.0, abs(h_raw[j]) - penalty)
            h[j] = np.sign(h_raw[j]) * magnitude
            h[j] = float(np.clip(h[j], -cfg.max_hedge_weight, cfg.max_hedge_weight))

        pre_var = float(w_c @ sigma_cc @ w_c)
        if pre_var <= _EPS:
            return zeros
        variance_reduction = float(w_c @ sigma_hc.T @ sigma_hh_inv @ sigma_hc @ w_c)
        effectiveness = variance_reduction / pre_var
        if effectiveness < cfg.min_hedge_effectiveness:
            return zeros

        overlay = pd.Series(h, index=hedges, dtype="float64")
        return overlay.reindex(cfg.hedge_universe).fillna(0.0)

    # -- core optimization ---------------------------------------------------

    def max_sharpe_weights(
        self,
        *,
        expected_returns: pd.Series,
        covariance: pd.DataFrame,
    ) -> pd.Series | None:
        """
        Long-only maximum-Sharpe (tangency) weights, deterministic.

        Method:
            1. Seed with w ∝ pinv(Σ)μ restricted to μ > 0 (classic tangency
               solution), long-only clipped and gross-normalized.
            2. Refine with a FIXED number of projected-gradient-ascent steps on
               S(w) = μᵀw / sqrt(wᵀΣw). Same inputs always produce the same
               weights -- no randomness anywhere.
            3. Return None when no asset has a positive expected return or the
               math degenerates, so callers fall back to the heuristic path.

        Note on horizons: expected returns share one horizon convention, so the
        argmax of Sharpe is unaffected by annualization constants; downstream
        code rescales to the volatility target regardless.
        """
        symbols = [s for s in expected_returns.index if s in covariance.index]
        if len(symbols) < 1:
            return None

        mu = expected_returns.reindex(symbols).fillna(0.0).to_numpy(dtype="float64")
        sigma = covariance.loc[symbols, symbols].to_numpy(dtype="float64")
        sigma = _psd_floor(sigma, self.config.covariance_eigen_floor)

        positive = mu > 0.0
        if not positive.any():
            return None

        # Step 1: tangency seed via pseudo-inverse (stable for singular Sigma).
        try:
            w = np.linalg.pinv(sigma) @ mu
        except np.linalg.LinAlgError:
            return None
        if not np.all(np.isfinite(w)):
            return None
        w = np.where(positive, np.clip(w, 0.0, None), 0.0)
        total = float(w.sum())
        if total <= _EPS:
            # Degenerate seed -> equal weight across positive-mu names.
            w = positive.astype("float64")
            total = float(w.sum())
        w = w / total

        # Step 2: fixed-step projected gradient ascent on Sharpe.
        step = 0.05
        for _ in range(max(int(self.config.max_sharpe_iterations), 1)):
            q = float(w @ sigma @ w)
            if not np.isfinite(q) or q <= _EPS:
                break
            qw = np.sqrt(q)
            grad = mu / qw - (float(mu @ w) / (q * qw)) * (sigma @ w)
            if not np.all(np.isfinite(grad)):
                break
            candidate = np.clip(w + step * grad, 0.0, None)
            cand_total = float(candidate.sum())
            if cand_total <= _EPS:
                break
            candidate = candidate / cand_total
            # Keep the step only when Sharpe does not deteriorate (monotone).
            s_new = float(mu @ candidate) / np.sqrt(float(candidate @ sigma @ candidate))
            s_old = float(mu @ w) / np.sqrt(q)
            if np.isfinite(s_new) and s_new >= s_old - 1e-12:
                w = candidate
            else:
                break

        result = pd.Series(w, index=symbols, dtype="float64")
        return result[result > 0.0] if bool((result > 0.0).any()) else None

    def optimize_core_portfolio(
        self,
        *,
        expected_returns: pd.Series,
        covariance: pd.DataFrame,
        previous_weights: pd.Series | None,
    ) -> pd.Series:
        """Build a constrained, volatility-targeted core allocation."""
        cfg = self.config
        if expected_returns is None or expected_returns.empty or covariance.empty:
            return pd.Series(dtype="float64")

        symbols = [s for s in expected_returns.index if s in covariance.index]
        if not symbols:
            return pd.Series(dtype="float64")

        mu = expected_returns.reindex(symbols).fillna(0.0)
        sigma = covariance.loc[symbols, symbols]
        vol = np.sqrt(np.clip(np.diag(sigma.to_numpy()), _EPS, None))
        vol = pd.Series(vol, index=symbols)

        score = mu / vol.clip(lower=_EPS)
        if not cfg.allow_core_shorts:
            score = score.clip(lower=0.0)
            keep = score > 0.0
        else:
            keep = score.abs() > 0.0

        weights: pd.Series | None = None

        # Primary path: long-only max-Sharpe tangency construction.
        if cfg.use_max_sharpe and not cfg.allow_core_shorts and keep.any():
            kept_syms = [s for s in symbols if bool(keep[s])]
            try:
                ms = self.max_sharpe_weights(
                    expected_returns=mu[kept_syms], covariance=sigma.loc[kept_syms, kept_syms]
                )
            except Exception:  # noqa: BLE001 -- optimizer must never crash allocation
                ms = None
            if ms is not None and not ms.empty:
                weights = pd.Series(0.0, index=symbols, dtype="float64")
                weights.loc[ms.index] = ms

        # Fallback heuristic: inverse-volatility-scaled momentum score.
        if weights is None:
            raw = pd.Series(0.0, index=symbols, dtype="float64")
            raw[keep] = score[keep] / vol[keep].clip(lower=_EPS)
            gross = raw.abs().sum()
            if gross <= _EPS:
                return pd.Series(0.0, index=symbols, dtype="float64")
            weights = raw / gross

        # Scale to the annualized volatility target.
        port_vol = float(np.sqrt(max(weights.values @ sigma.to_numpy() @ weights.values, _EPS)))
        if port_vol > _EPS:
            weights = weights * (cfg.volatility_target / port_vol)

        # Per-symbol caps, then rescale to gross/net exposure caps.
        weights = weights.clip(-cfg.max_symbol_weight, cfg.max_symbol_weight)
        weights = self._apply_exposure_caps(weights)

        # Turnover smoothing versus previous weights.
        if previous_weights is not None and not previous_weights.empty:
            prev = previous_weights.reindex(symbols).fillna(0.0)
            blend = 1.0 - min(max(cfg.turnover_penalty_bps / 100.0, 0.0), 0.9)
            weights = blend * weights + (1.0 - blend) * prev
            weights = weights.clip(-cfg.max_symbol_weight, cfg.max_symbol_weight)
            weights = self._apply_exposure_caps(weights)

        return weights

    def enforce_portfolio_constraints(
        self, combined: pd.Series, covariance: pd.DataFrame, regime: str
    ) -> pd.Series:
        """Apply per-symbol, hedge, gross, and net caps (regime-aware)."""
        cfg = self.config
        if combined.empty:
            return combined
        weights = combined.copy().astype("float64")

        for sym in weights.index:
            cap = (
                cfg.max_hedge_weight
                if sym in cfg.hedge_universe
                else cfg.max_symbol_weight
            )
            weights[sym] = float(np.clip(weights[sym], -cap, cap))

        # Regime tightens the gross budget in stressed states.
        regime_factor = {
            "risk_on": 1.0,
            "growth_slowdown": 0.8,
            "inflation_shock": 0.7,
            "liquidity_stress": 0.6,
            "crisis": 0.4,
        }.get(regime, 1.0)
        gross_cap = cfg.max_gross_exposure * regime_factor
        weights = self._apply_exposure_caps(weights, gross_cap=gross_cap)
        return weights

    def _apply_exposure_caps(
        self, weights: pd.Series, gross_cap: float | None = None
    ) -> pd.Series:
        cfg = self.config
        gross_cap = cfg.max_gross_exposure if gross_cap is None else gross_cap
        gross = float(weights.abs().sum())
        if gross > gross_cap and gross > _EPS:
            weights = weights * (gross_cap / gross)
        net = float(weights.sum())
        if abs(net) > cfg.max_net_exposure and abs(net) > _EPS:
            if not bool(cfg.allow_core_shorts) and net > 0.0:
                # SPEC-W7-01 item 6: a long-only book can never need a
                # NEGATIVE weight to pull net down. Scale the positive weights
                # PROPORTIONALLY instead of subtracting a constant from every
                # name (which drove zero/underweight names negative and turned
                # a long-only book into an unintentional short book).
                weights = weights * (float(cfg.max_net_exposure) / net)
            else:
                # Signed book: shift uniformly to pull net back within the cap.
                adjustment = (abs(net) - cfg.max_net_exposure) * np.sign(net)
                weights = weights - adjustment / len(weights)
        return weights

    # -- row assembly --------------------------------------------------------

    def build_target_rows(
        self,
        combined: pd.Series,
        mu: pd.Series,
        covariance: pd.DataFrame,
        regime: str,
        hedge_weights: pd.Series,
        *,
        as_of: datetime,
    ) -> dict[str, TargetAllocation]:
        """Assemble `TargetAllocation` rows carrying horizon + as_of metadata.

        `horizon_days` and `as_of` are mandatory on every row so the tactical
        edge gate can scale its cost hurdle per day and refuse a stale matrix
        (SPEC-W1-08 P0-A). `mu` NaN (model dispatch failed closed) is propagated
        as `expected_return=NaN` rather than coerced to 0, so the gate reason is
        "no usable edge" instead of a fabricated zero edge.
        """
        cfg = self.config
        horizon_days = int(cfg.horizon_days)
        rows: dict[str, TargetAllocation] = {}
        for sym in combined.index:
            w = float(combined[sym])
            is_hedge = sym in cfg.hedge_universe
            vol = (
                float(np.sqrt(max(covariance.loc[sym, sym], 0.0)))
                if sym in covariance.index
                else float("nan")
            )
            if abs(w) <= _EPS:
                bias: DirectionBias = "flat"
            elif is_hedge:
                bias = "hedge"
            elif w > 0:
                bias = "long"
            else:
                bias = "short"

            band = max(abs(w) * 0.25, 0.005)
            hedge_for = None
            hedge_ratio = None
            if is_hedge and abs(w) > _EPS:
                # Attribute the hedge to the largest core position it offsets.
                core_syms = [
                    s for s in cfg.core_universe if s in combined.index
                ]
                if core_syms:
                    hedge_for = max(core_syms, key=lambda s: abs(float(combined[s])))
                    hedge_ratio = self.compute_pair_hedge_ratio(
                        target_symbol=hedge_for,
                        hedge_symbol=sym,
                        covariance=covariance,
                    )

            rows[sym] = TargetAllocation(
                symbol=sym,
                target_weight=w,
                min_weight=w - band,
                max_weight=w + band,
                direction_bias=bias,
                volatility_ceiling=cfg.volatility_target,
                rebalance_priority=abs(w),
                horizon_days=horizon_days,
                as_of=as_of,
                hedge_for=hedge_for,
                hedge_ratio=hedge_ratio,
                expected_return=float(mu.get(sym, float("nan"))),
                expected_volatility=vol,
            )
        return rows

    # -- state / helpers -----------------------------------------------------

    def _load_return_panel(self, universe, as_of: datetime) -> pd.DataFrame:
        try:
            return self.feature_store.return_panel(
                universe=universe, as_of=as_of, lookback_days=400
            )
        except AttributeError:
            return pd.DataFrame()

    def _covariance_version(self, covariance: pd.DataFrame) -> str:
        if covariance.empty:
            return "cov-empty"
        return f"cov-{len(covariance.index)}x{len(covariance.columns)}"

    def _load_state(self) -> dict:
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as fh:
                    return json.load(fh)
            except Exception:  # noqa: BLE001 -- corrupt state -> start fresh
                return {}
        return {}

    def _load_previous_weights(self) -> pd.Series:
        state = self._load_state()
        weights = state.get("weights", {})
        if not weights:
            return pd.Series(dtype="float64")
        return pd.Series(weights, dtype="float64")

    def _load_previous_active_hedges(self) -> list[str]:
        return list(self._load_state().get("active_hedges", []))

    def _save_state(self, combined: pd.Series, active_hedges: list[str]) -> None:
        state = {
            "weights": {k: float(v) for k, v in combined.items()},
            "active_hedges": active_hedges,
        }
        try:
            directory = os.path.dirname(self.state_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.state_path, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
        except Exception as exc:  # noqa: BLE001 -- persistence must not crash run
            print(f"[strategist] Failed to persist state: {exc}")


class PortfolioStrategist:
    """Thin offensive-mode facade around :func:`allocate_offensive_catalysts`.

    The existing :class:`InterdayStrategist` behaviour (and every Wave 2
    ablation path) is unchanged; callers explicitly opt into the concentrated
    catalyst book by constructing this facade or by calling the module-level
    allocator directly.
    """

    def __init__(
        self,
        *,
        config: StrategistConfig | None = None,
        sgov_symbol: str = CATALYST_SGOV_SYMBOL,
    ) -> None:
        self.config = config
        if not isinstance(sgov_symbol, str) or not sgov_symbol.strip():
            raise ValueError("sgov_symbol must be a non-empty string")
        self.sgov_symbol = sgov_symbol.strip().upper()

    def allocate_offensive_catalysts(
        self,
        *,
        equity: object,
        candidates: object,
        expected_returns: Mapping[str, Any] | pd.Series,
        covariance: pd.DataFrame,
        intel_features: Mapping[str, Mapping[str, Any]] | None = None,
        as_of: datetime | None = None,
        sgov_symbol: str | None = None,
        max_symbol_weight: float = MAX_CATALYST_SYMBOL_WEIGHT,
        volatility_target_annual: float = VOLATILITY_TARGET_ANNUAL,
        max_pairwise_correlation: float = MAX_CATALYST_PAIRWISE_CORRELATION,
    ) -> OffensiveCatalystAllocation:
        return allocate_offensive_catalysts(
            equity=equity,
            candidates=candidates,
            expected_returns=expected_returns,
            covariance=covariance,
            intel_features=intel_features,
            as_of=as_of,
            sgov_symbol=self.sgov_symbol if sgov_symbol is None else sgov_symbol,
            max_symbol_weight=max_symbol_weight,
            volatility_target_annual=volatility_target_annual,
            max_pairwise_correlation=max_pairwise_correlation,
        )

    def evaluate_catalyst_exit(self, **kwargs: Any) -> Any:
        """Exits are always ``reduce_only=True`` on any of the four triggers."""
        return _evaluate_catalyst_exit(**kwargs)
