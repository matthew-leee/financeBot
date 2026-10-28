"""
Model (de)serialization.

XGBoost has first-class JSON serialization via Booster.save_model("*.json"),
which is portable, human-inspectable, and version-stable. We pair it with a
small sidecar meta file that pins the exact feature order + thresholds so the
live path can never silently drift from what was trained.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import threading

import numpy as np
import pandas as pd
from xgboost import XGBClassifier, XGBRegressor

import config
from src.data import FEATURE_COLUMNS


# A real XGBoost JSON model is multi-KB and the sidecar meta is a few hundred
# bytes. Anything <= 1 byte is a missing/empty/placeholder artifact.
_MIN_ARTIFACT_BYTES = 2


class ModelArtifactError(RuntimeError):
    """Raised when the trained model artifacts are missing/empty/placeholder."""


def verify_model_artifacts(
    model_path: str | None = None,
    meta_path: str | None = None,
) -> None:
    """
    Fail-fast validation of the trained model artifacts.

    Checks that both the model JSON and the feature-metadata sidecar exist and
    are not empty or a 1-byte placeholder. Raises ModelArtifactError with a
    clear, actionable message otherwise. Call this at startup BEFORE any capital
    is put at risk.
    """
    model_path = model_path or config.MODEL_PATH
    meta_path = meta_path or config.FEATURE_META_PATH

    problems: list[str] = []
    for label, path in (("Model", model_path), ("Feature metadata", meta_path)):
        if not os.path.exists(path):
            problems.append(f"  - {label} file is MISSING: {path}")
            continue
        size = os.path.getsize(path)
        if size < _MIN_ARTIFACT_BYTES:
            problems.append(
                f"  - {label} file is EMPTY/placeholder ({size} byte(s)): {path}"
            )

    if problems:
        raise ModelArtifactError(
            "Trained model artifacts are not ready:\n"
            + "\n".join(problems)
            + "\n\n  >> Run `python train.py` to train and save a model before "
            "starting the\n     live loop (run_bot.py) or the backtester "
            "(backtest.py)."
        )


def save_model(model: XGBClassifier, report_summary: dict) -> None:
    """Persist the model to JSON and write the feature/threshold sidecar."""
    os.makedirs(os.path.dirname(config.MODEL_PATH), exist_ok=True)

    # Native XGBoost JSON -> zero-dependency, forward-compatible artifact.
    model.save_model(config.MODEL_PATH)

    meta = {
        "feature_columns": FEATURE_COLUMNS,
        "buy_threshold": config.BUY_THRESHOLD,
        "sell_threshold": config.SELL_THRESHOLD,
        "bar_timeframe": config.BAR_TIMEFRAME,
        "validation": report_summary,
    }
    with open(config.FEATURE_META_PATH, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)

    print(f"[model_io] Saved model -> {config.MODEL_PATH}")
    print(f"[model_io] Saved meta  -> {config.FEATURE_META_PATH}")


def _meta_horizon_days(raw: object) -> int | None:
    """Declared holding horizon from artifact metadata (integral, >= 1) or None.

    A FRACTIONAL value is not a horizon: ``1.9`` days means the model's own
    metadata is inconsistent, so it is rejected (``None``) rather than silently
    truncated to ``1`` -- truncation would invent a hurdle (``MIN_TRADE_EDGE_BPS
    * horizon``) the artifact never declared. Integral floats (``2.0``) and a
    numeric string (``"3"``) are still accepted.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, float) and not raw.is_integer():
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 1 else None


def _meta_expected_return(raw: object) -> float | None:
    """Declared expected return (fraction) from metadata, or None when unusable."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(value):
        return None
    return value


class LoadedModel:
    """Thin, deterministic wrapper around a loaded booster + its metadata."""

    def __init__(self, model: XGBClassifier, meta: dict) -> None:
        self._model = model
        self.feature_columns: list[str] = meta["feature_columns"]
        self.buy_threshold: float = meta["buy_threshold"]
        self.sell_threshold: float = meta["sell_threshold"]
        # SPEC-W2-04 I1: the net-edge hurdle needs the model's DECLARED horizon
        # and directional expectation. Older artifacts predate that contract, so
        # both stay ``None`` when the sidecar does not state them -- the hurdle
        # then fails closed rather than inventing a horizon for a live entry.
        self.horizon_days: int | None = _meta_horizon_days(meta.get("horizon_days"))
        self.expected_return: float | None = _meta_expected_return(
            meta.get("expected_return")
        )

    def predict_up_proba(self, features_row: pd.DataFrame) -> float:
        """
        Return P(next bar up) for a single feature row.

        Enforces exact column order so a reordered/renamed feature can never be
        fed to the model unnoticed.
        """
        ordered = features_row[self.feature_columns]
        proba = self._model.predict_proba(ordered)[:, 1]
        return float(proba[-1])


def load_model() -> LoadedModel:
    """Load the JSON model + sidecar meta for the live loop."""
    # Fail fast on missing/empty/placeholder artifacts with a clear message.
    verify_model_artifacts()

    model = XGBClassifier()
    model.load_model(config.MODEL_PATH)

    with open(config.FEATURE_META_PATH, "r", encoding="utf-8") as fh:
        meta = json.load(fh)

    return LoadedModel(model, meta)



# ===========================================================================
# ADDITIVE: Multi-role Model Registry for the Dual-Horizon Engine
# ===========================================================================
# The legacy load_model()/verify_model_artifacts()/LoadedModel above are the
# single-model contract used by the legacy engine and are intentionally left
# untouched. The registry below layers a role-keyed multi-model loader on top so
# the strategist can ask for "expected_return", "regime", etc. independently.

from dataclasses import dataclass
from typing import Literal, Protocol

ModelRole = Literal[
    "legacy_direction",
    "expected_return",
    "regime",
    "covariance",
    "tactical",
]

# A role's estimator family is part of its contract, not a per-run detail: the
# expected-return model regresses a continuous return, every other role outputs
# a class/probability. Serializing one as the other silently changes what the
# strategist sees (a hard {0,1} label instead of a return), so the mapping is
# pinned in code and enforced at save, load and verify time.
EstimatorType = Literal["regressor", "classifier"]

_ROLE_ESTIMATOR_CONTRACT: dict[str, EstimatorType] = {
    "expected_return": "regressor",
    "up_direction": "classifier",
    "regime": "classifier",
    "tactical": "classifier",
}

# Default objective per estimator family. Used when the model object itself
# cannot report one (in-memory doubles registered by tests/fallbacks).
_DEFAULT_OBJECTIVE: dict[EstimatorType, str] = {
    "regressor": "reg:squarederror",
    "classifier": "binary:logistic",
}


def _objective_family(objective: str) -> EstimatorType | None:
    """Map an XGBoost objective name to the estimator family that owns it."""
    name = str(objective or "").strip()
    if not name:
        return None
    if name.startswith("reg:"):
        return "regressor"
    if name.startswith("binary:") or name.startswith("multi:"):
        return "classifier"
    return None


class InferenceModel(Protocol):
    """Minimal inference contract used by the registry and strategist."""

    def predict(self, x: pd.DataFrame) -> pd.Series:
        """Return model output indexed like x."""
        ...


@dataclass(frozen=True)
class ModelArtifact:
    """Role-keyed trained artifact metadata.

    ``estimator_type`` and ``objective`` are part of the on-disk contract: a
    regressor artifact must never be deserialized as an XGBClassifier (wrong
    objective and clipped outputs), so both are required in registry.json and
    checked by :meth:`ModelRegistry.verify`.
    """

    role: ModelRole
    model_path: str
    feature_columns: tuple[str, ...]
    horizon: Literal["interday", "intraday"]
    validation: dict
    trained_at: str
    estimator_type: EstimatorType
    objective: str


class _OrderedModel:
    """
    Wrapper enforcing exact feature-column order before inference.

    This is the registry analogue of LoadedModel.predict_up_proba''s column
    guard: a reordered or missing feature can never silently reach the model.

    Estimator semantics are also enforced here. ``XGBClassifier.predict()``
    returns hard {0,1} labels, which destroys any signal a caller ranks on, so
    classifier roles always surface P(class 1) from ``predict()`` as well as
    from ``predict_proba()``. Regressor roles return raw continuous scores and
    are never clipped.
    """

    def __init__(
        self,
        model: object,
        feature_columns: tuple[str, ...],
        *,
        estimator_type: EstimatorType = "regressor",
    ) -> None:
        self._model = model
        self.feature_columns: tuple[str, ...] = tuple(feature_columns)
        self.estimator_type: EstimatorType = estimator_type

    @property
    def exposes_probabilities(self) -> bool:
        """True when this role/model can report class-1 probabilities."""
        return self.estimator_type == "classifier" and callable(
            getattr(self._model, "predict_proba", None)
        )

    def _ordered(self, x: pd.DataFrame) -> pd.DataFrame:
        missing = [c for c in self.feature_columns if c not in x.columns]
        if missing:
            raise ModelArtifactError(
                "Feature matrix is missing required columns for model: "
                f"{missing}"
            )
        return x[list(self.feature_columns)]

    def predict_proba(self, x: pd.DataFrame) -> pd.Series:
        """Return P(class 1) indexed like ``x`` for classifier roles."""
        predict_proba = getattr(self._model, "predict_proba", None)
        if not callable(predict_proba):
            raise ModelArtifactError(
                "Model does not expose predict_proba(), so it cannot serve a "
                "classifier role."
            )
        values = np.asarray(predict_proba(self._ordered(x)), dtype="float64")
        if values.ndim == 2:
            # Two-column output -> class-1 column; single-column output is
            # already the positive-class probability.
            values = values[:, 1] if values.shape[1] > 1 else values[:, 0]
        return pd.Series(values, index=x.index, dtype="float64")

    def predict(self, x: pd.DataFrame) -> pd.Series:
        if self.exposes_probabilities:
            return self.predict_proba(x)
        raw = self._model.predict(self._ordered(x))
        if isinstance(raw, pd.Series):
            return raw.reindex(x.index)
        return pd.Series(np.asarray(raw, dtype="float64"), index=x.index)


def _read_booster_objective(model_path: str) -> str:
    """
    Return the objective recorded inside a native XGBoost JSON booster.

    Read BEFORE instantiating any estimator: XGBoost will happily load a
    regressor booster into an XGBClassifier (and vice versa) and only misbehave
    at predict time, which is far too late for a live trading loop.
    """
    try:
        with open(model_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ModelArtifactError(
            f"Model artifact is not readable JSON ({model_path}): {exc}. "
            "Remedy: re-run training to regenerate the artifact."
        ) from exc

    learner = payload.get("learner") if isinstance(payload, dict) else None
    if not isinstance(learner, dict):
        raise ModelArtifactError(
            f"Model artifact {model_path} has no 'learner' section, so it is not "
            "a native XGBoost JSON model. Remedy: retrain and re-save the role."
        )

    objective = learner.get("objective")
    if isinstance(objective, dict):
        name = objective.get("name")
    elif isinstance(objective, str):
        name = objective
    else:
        name = None
    if not isinstance(name, str) or not name.strip():
        # Older XGBoost JSON layouts keep the objective in a params block.
        for block in ("learner_train_param", "learner_model_param"):
            params = learner.get(block)
            if isinstance(params, dict) and isinstance(params.get("objective"), str):
                name = params["objective"]
                break
    if not isinstance(name, str) or not name.strip():
        raise ModelArtifactError(
            f"Model artifact {model_path} does not record an objective, so its "
            "estimator contract cannot be verified. Remedy: retrain with an "
            "explicit objective and re-save the role."
        )
    return name.strip()


def _load_registry_model_file(model_path: str, *, estimator_type: EstimatorType) -> object:
    """
    Load a role model artifact from disk, dispatching on its estimator type.

    Fail-closed in four steps: presence/size, recorded objective family, the
    objective <-> ``estimator_type`` match, then the actual XGBoost load. Any
    failure raises ``ModelArtifactError`` (never a bare exception), so callers
    can distinguish "artifact is not fit to trade" from other bugs.
    """
    if estimator_type not in _DEFAULT_OBJECTIVE:
        raise ModelArtifactError(
            f"Unknown estimator_type {estimator_type!r}; expected one of "
            f"{sorted(_DEFAULT_OBJECTIVE)}."
        )
    if not os.path.exists(model_path):
        raise ModelArtifactError(f"Model artifact file is MISSING: {model_path}")
    size = os.path.getsize(model_path)
    if size < _MIN_ARTIFACT_BYTES:
        raise ModelArtifactError(
            f"Model artifact file is EMPTY/placeholder ({size} byte(s)): "
            f"{model_path}"
        )

    stored_objective = _read_booster_objective(model_path)
    stored_family = _objective_family(stored_objective)
    if stored_family is None:
        raise ModelArtifactError(
            f"Model artifact {model_path} records objective "
            f"'{stored_objective}', which does not map to a known estimator "
            "family (expected 'reg:*', 'binary:*' or 'multi:*')."
        )
    if stored_family != estimator_type:
        raise ModelArtifactError(
            f"Model artifact {model_path} was trained with objective "
            f"'{stored_objective}' ({stored_family}) but is registered as "
            f"{estimator_type!r}. Refusing to load the wrong estimator. "
            "Remedy: retrain the role or fix its registry.json entry."
        )

    model = XGBRegressor() if estimator_type == "regressor" else XGBClassifier()
    try:
        model.load_model(model_path)
    except Exception as exc:  # noqa: BLE001 -- any loader failure is fatal here
        raise ModelArtifactError(
            f"Model artifact {model_path} could not be loaded as "
            f"{estimator_type!r}: {exc}. Remedy: re-run training to regenerate "
            "the artifact."
        ) from exc
    return model


def _infer_estimator_from_model(model: object) -> EstimatorType | None:
    """Return the estimator family a real XGBoost model object belongs to."""
    if isinstance(model, XGBRegressor):
        return "regressor"
    if isinstance(model, XGBClassifier):
        return "classifier"
    return None


def _infer_objective_from_model(model: object) -> str | None:
    """Return the objective an XGBoost model object reports, if any."""
    objective = getattr(model, "objective", None)
    if isinstance(objective, str) and objective.strip():
        return objective.strip()
    return None


def _resolve_estimator_contract(
    role: str,
    model: object,
    *,
    estimator_type: EstimatorType | None,
    objective: str | None,
    require_known_role: bool,
) -> tuple[EstimatorType, str]:
    """
    Resolve (estimator_type, objective) for a role, failing closed.

    Precedence: explicit argument, then the model object (``isinstance``), then
    the role's pinned contract. When nothing pins the estimator family the call
    is ambiguous and raises ``ModelArtifactError`` rather than guessing.
    """
    if estimator_type is not None:
        if estimator_type not in _DEFAULT_OBJECTIVE:
            raise ModelArtifactError(
                f"Unknown estimator_type {estimator_type!r} for role '{role}'; "
                f"expected one of {sorted(_DEFAULT_OBJECTIVE)}."
            )
        resolved_type: EstimatorType = estimator_type
    else:
        inferred = _infer_estimator_from_model(model)
        if inferred is None:
            inferred = _ROLE_ESTIMATOR_CONTRACT.get(role)
        if inferred is None:
            raise ModelArtifactError(
                f"Cannot infer estimator_type for role '{role}' from model "
                f"{type(model).__name__}: no explicit value and no role "
                "contract entry. Pass estimator_type='regressor' or "
                "'classifier' explicitly."
            )
        resolved_type = inferred

    expected_type = _ROLE_ESTIMATOR_CONTRACT.get(role)
    if expected_type is None:
        if require_known_role:
            raise ModelArtifactError(
                f"Unknown model role '{role}': it is not in "
                f"_ROLE_ESTIMATOR_CONTRACT ({sorted(_ROLE_ESTIMATOR_CONTRACT)}), "
                "so no estimator type can be assumed. Add the role to the "
                "contract before registering it."
            )
    elif resolved_type != expected_type:
        raise ModelArtifactError(
            f"Role '{role}' is pinned to estimator type '{expected_type}' by "
            f"_ROLE_ESTIMATOR_CONTRACT but the model/artifact is "
            f"'{resolved_type}'. Refusing to register a mismatched contract."
        )

    if objective is not None:
        resolved_objective = str(objective).strip()
        if not resolved_objective:
            raise ModelArtifactError(
                f"objective for role '{role}' must be a non-empty string."
            )
    else:
        resolved_objective = (
            _infer_objective_from_model(model) or _DEFAULT_OBJECTIVE[resolved_type]
        )

    objective_family = _objective_family(resolved_objective)
    if objective_family is not None and objective_family != resolved_type:
        raise ModelArtifactError(
            f"objective '{resolved_objective}' belongs to estimator family "
            f"'{objective_family}', not '{resolved_type}' (role '{role}')."
        )
    return resolved_type, resolved_objective


def _role_contract_problem(role: str, art: ModelArtifact) -> str | None:
    """Return why ``art`` violates the role's pinned contract, or ``None``.

    This is the ONE guard shared by every path that can produce a loaded model
    (registry.json metadata load, in-memory ``register``, ``verify`` and
    ``load``/``predict``), so a mismatch cannot survive on any single route.
    It names the role, the expected estimator type and the actual one -- the
    three facts an operator needs to repair registry.json.

    Why it exists: ``load()`` used to dispatch solely on ``art.estimator_type``,
    so a hand-edited registry.json mapping ``expected_return`` to a *classifier*
    booster was loaded (and predicted {0,1} labels instead of a return) unless
    the caller happened to call ``verify()`` first. SPEC-W1-06 I1 requires that
    no code path can load ``expected_return`` as a classifier.
    """
    expected_type = _ROLE_ESTIMATOR_CONTRACT.get(role)
    if expected_type is None:
        return (
            f"Model role '{role}' is not part of the estimator contract "
            f"({sorted(_ROLE_ESTIMATOR_CONTRACT)}), so its estimator type "
            f"cannot be validated (artifact declares "
            f"'{getattr(art, 'estimator_type', '<unset>')}'); refusing to "
            "assume one."
        )
    actual_type = getattr(art, "estimator_type", None)
    if actual_type != expected_type:
        return (
            f"Model role '{role}' violates _ROLE_ESTIMATOR_CONTRACT: expected "
            f"estimator type '{expected_type}' but the artifact declares "
            f"'{actual_type}'; refusing to load a mismatched model."
        )
    if not str(getattr(art, "objective", "") or "").strip():
        return (
            f"Model role '{role}' declares an empty objective; the booster's "
            "training objective is unknown, so its predictions cannot be "
            "trusted."
        )
    return None


class ModelRegistry:
    """
    Multi-model loader keyed by role.

    Metadata lives in <registry_dir>/registry.json:

        {
          "expected_return": {
            "model_path": "models/registry/expected_return.json",
            "feature_columns": ["ret_20", "vol_63", ...],
            "horizon": "interday",
            "estimator_type": "regressor",
            "objective": "reg:squarederror",
            "evidence_grade": "performance",
            "validation": {...},
            "trained_at": "2026-01-01T00:00:00Z"
          },
          ...
        }

    In-memory models can also be registered directly (used heavily in tests and
    by deterministic fallback logic) via register().

    Loading is fail-closed: a corrupt registry.json, an entry missing
    ``estimator_type``/``objective``, or an artifact whose booster objective
    contradicts the declared estimator type raises ``ModelArtifactError``
    instead of silently producing a model that is not the registered one.
    """

    def __init__(self, registry_dir: str | None = None) -> None:
        self.registry_dir = registry_dir or config.MODEL_REGISTRY_DIR
        self._artifacts: dict[str, ModelArtifact] = {}
        self._loaded: dict[str, _OrderedModel] = {}
        self._load_metadata()

    def _load_metadata(self) -> None:
        path = os.path.join(self.registry_dir, "registry.json")
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as exc:  # noqa: BLE001 -- corrupt registry is fatal
            raise ModelArtifactError(
                f"registry.json is corrupt/unreadable ({path}): {exc}. "
                "Remedy: repair the file or delete it and re-run training so "
                "every role is re-registered with a verified estimator contract."
            ) from exc
        if raw is None:
            return
        if not isinstance(raw, dict):
            raise ModelArtifactError(
                f"registry.json must contain a role -> entry mapping ({path}), "
                f"found {type(raw).__name__}. Remedy: repair or re-run training."
            )
        for role, meta in raw.items():
            if not isinstance(meta, dict):
                raise ModelArtifactError(
                    f"registry.json entry for role '{role}' ({path}) is not an "
                    f"object (found {type(meta).__name__}). Remedy: re-run "
                    "training to rewrite the entry."
                )
            model_path = str(meta.get("model_path", "") or "")
            estimator_type = meta.get("estimator_type")
            objective = meta.get("objective")
            if not isinstance(estimator_type, str) or not estimator_type.strip():
                raise ModelArtifactError(
                    f"registry.json entry for role '{role}' "
                    f"(model '{model_path or '<unset>'}') is missing the "
                    "required 'estimator_type' field, so the artifact could be "
                    "loaded with the wrong estimator. Remedy: re-run training "
                    "(train_dual.py) or add \"estimator_type\" to the entry "
                    "(expected_return=regressor, others=classifier)."
                )
            estimator_type = estimator_type.strip()
            if estimator_type not in _DEFAULT_OBJECTIVE:
                raise ModelArtifactError(
                    f"registry.json entry for role '{role}' "
                    f"(model '{model_path or '<unset>'}') declares unknown "
                    f"estimator_type {estimator_type!r}; expected one of "
                    f"{sorted(_DEFAULT_OBJECTIVE)}. Remedy: re-run training."
                )
            if not isinstance(objective, str) or not objective.strip():
                raise ModelArtifactError(
                    f"registry.json entry for role '{role}' "
                    f"(model '{model_path or '<unset>'}') is missing the "
                    "required 'objective' field. Remedy: re-run training "
                    "(train_dual.py) or add \"objective\" to the entry."
                )
            artifact = ModelArtifact(
                role=role,
                model_path=model_path,
                feature_columns=tuple(meta.get("feature_columns", ()) or ()),
                horizon=meta.get("horizon", "interday"),
                validation=meta.get("validation", {}) or {},
                trained_at=str(meta.get("trained_at", "") or ""),
                estimator_type=estimator_type,  # type: ignore[arg-type]
                objective=objective.strip(),
            )
            # SPEC-W1-06 I1: the role's pinned estimator family is checked
            # here, BEFORE the artifact is recorded and long before any code can
            # construct a model from it. A hand-edited registry.json that maps
            # `expected_return` to a classifier booster used to be loadable
            # through load()/predict() without ever calling verify(); now such
            # a registry cannot even be opened.
            contract_problem = _role_contract_problem(role, artifact)
            if contract_problem is not None:
                raise ModelArtifactError(
                    f"registry.json entry for role '{role}' "
                    f"(model '{model_path or '<unset>'}', {path}) is invalid: "
                    f"{contract_problem} Remedy: re-run training "
                    "(train_dual.py) so the role is re-registered with its "
                    "pinned estimator contract, or repair the entry."
                )
            self._artifacts[role] = artifact

    def register(
        self,
        role: ModelRole,
        model: object,
        *,
        feature_columns: tuple[str, ...],
        horizon: Literal["interday", "intraday"] = "interday",
        validation: dict | None = None,
        trained_at: str = "",
        estimator_type: EstimatorType | None = None,
        objective: str | None = None,
    ) -> None:
        """Register an in-memory model (predict-capable) under a role.

        ``estimator_type`` is inferred from a real ``XGBRegressor``/
        ``XGBClassifier`` when omitted, and otherwise defaults to the role's
        pinned contract (``_ROLE_ESTIMATOR_CONTRACT``) so lightweight test
        doubles register cleanly without pretending to be a specific class.

        The artifact is validated against the role's pinned contract BEFORE it
        is stored or wrapped, so an in-memory registration can never create the
        same role/estimator mismatch that registry.json is checked for.
        """
        resolved_type, resolved_objective = _resolve_estimator_contract(
            role,
            model,
            estimator_type=estimator_type,
            objective=objective,
            require_known_role=True,
        )
        columns = tuple(feature_columns)
        artifact = ModelArtifact(
            role=role,
            model_path="<in-memory>",
            feature_columns=columns,
            horizon=horizon,
            validation=validation or {},
            trained_at=trained_at,
            estimator_type=resolved_type,
            objective=resolved_objective,
        )
        contract_problem = _role_contract_problem(role, artifact)
        if contract_problem is not None:
            raise ModelArtifactError(
                f"Refusing to register role '{role}': {contract_problem}"
            )
        self._artifacts[role] = artifact
        self._loaded[role] = _OrderedModel(
            model, columns, estimator_type=resolved_type
        )

    def roles(self) -> tuple[str, ...]:
        """Return all known artifact roles."""
        return tuple(self._artifacts)

    def artifact(self, role: ModelRole) -> ModelArtifact:
        """Return artifact metadata for a role or raise if absent."""
        art = self._artifacts.get(role)
        if art is None:
            raise ModelArtifactError(f"No registered model artifact for role '{role}'.")
        return art

    def verify(self, required_roles: tuple[ModelRole, ...]) -> None:
        """Raise ModelArtifactError if any required role is missing or invalid.

        Checks the role against the pinned estimator contract, the declared
        estimator/objective fields, file presence/size, and finally that the
        on-disk booster actually loads under the declared estimator type. This
        method is read-only: registry.json is never rewritten or re-saved.
        """
        problems: list[str] = []
        for role in required_roles:
            art = self._artifacts.get(role)
            if art is None:
                problems.append(f"  - Required model role is MISSING: '{role}'")
                continue

            contract_problem = _role_contract_problem(role, art)
            if contract_problem is not None:
                problems.append(f"  - {contract_problem}")
            if art.estimator_type not in _DEFAULT_OBJECTIVE:
                problems.append(
                    f"  - Model role '{role}' declares unsupported "
                    f"estimator_type '{art.estimator_type}'."
                )
            if not art.feature_columns:
                problems.append(
                    f"  - Model role '{role}' declares no feature_columns."
                )
            if role not in self._loaded and art.model_path not in ("", "<in-memory>"):
                if not os.path.exists(art.model_path):
                    problems.append(
                        f"  - Model role '{role}' file is MISSING: {art.model_path}"
                    )
                elif os.path.getsize(art.model_path) < _MIN_ARTIFACT_BYTES:
                    problems.append(
                        f"  - Model role '{role}' file is EMPTY/placeholder: "
                        f"{art.model_path}"
                    )
                elif art.estimator_type in _DEFAULT_OBJECTIVE:
                    # Prove the artifact is loadable by the declared estimator
                    # now, not at the first live prediction. No caching here so
                    # verify() stays idempotent and side-effect free.
                    try:
                        _load_registry_model_file(
                            art.model_path, estimator_type=art.estimator_type
                        )
                    except ModelArtifactError as exc:
                        problems.append(
                            f"  - Model role '{role}' artifact failed validation: "
                            f"{exc}"
                        )
        if problems:
            raise ModelArtifactError(
                "Model registry is not ready:\n" + "\n".join(problems)
            )

    def load(self, role: ModelRole) -> _OrderedModel:
        """Load a role model, enforcing the role's estimator contract first.

        SPEC-W1-06 I1: the contract is re-checked on EVERY load, not only in
        ``verify()``. ``load()``/``predict()`` are reachable without a verify
        call (strategist hot paths, in-memory registrations), so verifying the
        role↔estimator pair here is what makes 'no code path can load
        expected_return as a classifier' true rather than aspirational. The
        check runs BEFORE the booster file is touched.
        """
        if role in self._loaded:
            # ``_loaded`` is only populated by register()/load(), each of which
            # validated the contract before storing, but the cached artifact is
            # checked anyway so a future code path that mutates _artifacts (or
            # _loaded) cannot bypass the guard.
            art = self._artifacts.get(role)
            if art is not None:
                contract_problem = _role_contract_problem(role, art)
                if contract_problem is not None:
                    raise ModelArtifactError(
                        f"Refusing to use model role '{role}': {contract_problem}"
                    )
            return self._loaded[role]
        art = self.artifact(role)
        contract_problem = _role_contract_problem(role, art)
        if contract_problem is not None:
            raise ModelArtifactError(
                f"Refusing to load model role '{role}': {contract_problem}"
            )
        model = _load_registry_model_file(
            art.model_path, estimator_type=art.estimator_type
        )
        wrapped = _OrderedModel(
            model, art.feature_columns, estimator_type=art.estimator_type
        )
        self._loaded[role] = wrapped
        return wrapped

    def predict(self, role: ModelRole, features: pd.DataFrame) -> pd.Series:
        """Order features per artifact metadata, then call the role model."""
        return self.load(role).predict(features)


def _fsync_directory(directory: str) -> None:
    """Best-effort directory fsync so a rename survives a crash."""
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _read_registry_entries(path: str) -> dict:
    """Read registry.json for an update; corrupt content is fatal.

    Silently rebuilding a corrupt registry would drop every other registered
    role, so the file is preserved for inspection and the caller must repair
    (or delete) it deliberately.
    """
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh) or {}
    except Exception as exc:  # noqa: BLE001 -- corrupt registry is fatal
        raise ModelArtifactError(
            f"registry.json is corrupt/unreadable ({path}): {exc}. "
            "Refusing to overwrite it, because silently rebuilding would drop "
            "every other registered role. Remedy: repair the file or delete it "
            "and re-run training for all roles."
        ) from exc
    if not isinstance(raw, dict):
        raise ModelArtifactError(
            f"registry.json must contain a role -> entry mapping ({path}), "
            f"found {type(raw).__name__}. Remedy: repair or re-run training."
        )
    return raw


def _atomic_write_text(path: str, text: str) -> None:
    """Write ``text`` to ``path`` via temp file + fsync + os.replace.

    An interrupted write can therefore never leave a half-written or corrupt
    registry.json behind: readers see either the old file or the new one.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise
    _fsync_directory(directory)


# Name of the exclusive inter-process/thread lock file inside a registry
# directory. Every ``save_registry_artifact`` call for that directory serialises
# on it, so two concurrent trainers can never interleave a
# read-modify-write of registry.json (which would drop one role's entry).
_REGISTRY_LOCK_FILENAME = ".registry.lock"


@contextlib.contextmanager
def _registry_lock(directory: str):
    """Hold an exclusive ``flock`` on ``<directory>/.registry.lock``.

    ``fcntl.flock`` locks the open file description, so it excludes BOTH other
    processes and other threads of this process (each caller opens its own fd).
    Advisory locks are released automatically if the holder dies, so a crashed
    trainer can never wedge the registry.
    """
    os.makedirs(directory, exist_ok=True)
    lock_path = os.path.join(directory, _REGISTRY_LOCK_FILENAME)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield lock_path
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _validate_feature_columns(role: str, feature_columns: object) -> list[str]:
    """Fail closed on unusable feature metadata before anything is written.

    The ordered column list IS the live inference contract: an empty, blank,
    duplicated or non-string column makes the reloaded booster unusable (or
    silently feature-shifted), so it is rejected at save time.
    """
    if isinstance(feature_columns, (str, bytes)) or feature_columns is None:
        raise ModelArtifactError(
            f"feature_columns for role '{role}' must be a sequence of column "
            f"names, got {type(feature_columns).__name__}."
        )
    try:
        columns = [str(column) for column in feature_columns]
    except TypeError as exc:
        raise ModelArtifactError(
            f"feature_columns for role '{role}' must be iterable."
        ) from exc
    if not columns:
        raise ModelArtifactError(
            f"feature_columns for role '{role}' is empty: a model registered "
            "without its ordered feature list can never be served safely."
        )
    if any(not column.strip() for column in columns):
        raise ModelArtifactError(
            f"feature_columns for role '{role}' contains a blank column name."
        )
    if len(set(columns)) != len(columns):
        raise ModelArtifactError(
            f"feature_columns for role '{role}' contains duplicates: the "
            "ordered feature contract must be unambiguous."
        )
    return columns


def _fsync_file(path: str) -> None:
    """Best-effort fsync of a regular file's contents."""
    try:
        with open(path, "rb+") as handle:
            os.fsync(handle.fileno())
    except OSError:
        pass


def save_registry_artifact(
    role: str,
    model: object,
    *,
    feature_columns: tuple[str, ...] | list[str],
    horizon: Literal["interday", "intraday"] = "interday",
    validation: dict | None = None,
    registry_dir: str | None = None,
    estimator_type: EstimatorType | None = None,
    objective: str | None = None,
    allow_ic_only: bool = False,
) -> str:
    """
    Persist a trained role model + register it in <registry_dir>/registry.json.

    Additive training-side helper: writes the native XGBoost artifact to
    <registry_dir>/<role>.json and replaces that role's metadata entry in
    registry.json, leaving unrelated roles untouched. Returns the model path.

    Fail-closed guarantees:

    * the role must be in ``_ROLE_ESTIMATOR_CONTRACT`` and the resolved
      ``estimator_type`` must match it (a regressor role can never be persisted
      as a classifier);
    * ``estimator_type``/``objective`` are inferred from the model object when
      not supplied; an ambiguous model raises instead of guessing;
    * a ``validation['evidence_grade']`` other than ``"performance"`` is
      refused unless ``allow_ic_only=True`` -- defense in depth behind
      ``src.validation.assert_validation_gate``;
    * ``feature_columns`` must be a non-empty, duplicate-free list of column
      names (the reloaded booster is useless without its ordered contract);
    * everything that mutates on-disk state runs under an exclusive
      ``flock`` on ``<registry_dir>/.registry.lock``, so concurrent writers
      serialise on the read-modify-write of registry.json instead of losing
      each other's role entries;
    * the new booster is STAGED to ``<role>.json.tmp.<pid>.<tid>.json`` and
      reloaded under the declared estimator before it is promoted, so a
      rejected candidate never destroys the role's previously valid artifact;
    * the model file and registry.json are updated as one pair: the previous
      booster is moved to ``<role>.json.bak.<pid>.<tid>``, the new one is
      renamed into place, and if writing/replacing registry.json fails the
      backup is restored before ``ModelArtifactError`` is raised. registry.json
      itself is written via temp file + fsync + ``os.replace``.

    The upshot: an interrupted re-registration leaves the PREVIOUS booster and
    the PREVIOUS ``feature_columns`` in registry.json as a consistent, working
    pair -- never a new booster behind old column metadata.

    The live ModelRegistry picks this up on next construction, so a freshly
    trained strategist model is verified and loaded with strict column order.
    """
    import datetime as _dt

    directory = registry_dir or config.MODEL_REGISTRY_DIR

    resolved_type, resolved_objective = _resolve_estimator_contract(
        role,
        model,
        estimator_type=estimator_type,
        objective=objective,
        require_known_role=True,
    )

    # Defense in depth (SPEC-W1-05 I2/I4): training-side gate already refused
    # ic_only unless explicitly accepted; a direct caller bypassing the gate
    # must repeat the opt-in.
    grade = (validation or {}).get("evidence_grade", "ic_only")
    if grade != "performance" and not allow_ic_only:
        raise ModelArtifactError(
            "refusing to register an artifact without cost-adjusted performance "
            f"evidence (evidence_grade={grade!r}, role={role!r}). Pass "
            "allow_ic_only=True only for a deliberate, documented IC-only "
            "promotion."
        )

    columns = _validate_feature_columns(role, feature_columns)

    save_fn = getattr(model, "save_model", None)
    if not callable(save_fn):
        raise ModelArtifactError(
            f"Model for role '{role}' has no save_model() -- cannot persist."
        )

    registry_path = os.path.join(directory, "registry.json")
    model_path = os.path.join(directory, f"{role}.json")
    # Staged/backup names carry pid + thread id so two concurrent writers (in
    # this process or another) can never collide on a temp path. The staged
    # name keeps the ``.json`` suffix because XGBoost chooses its serialization
    # format from the file extension.
    suffix = f"{os.getpid()}.{threading.get_ident()}"
    staged_path = f"{model_path}.tmp.{suffix}.json"
    backup_path = f"{model_path}.bak.{suffix}"

    def _validate_candidate(candidate_path: str) -> None:
        # A booster whose recorded objective contradicts the declared estimator
        # is rejected here (against the staged file) rather than at the first
        # live prediction.
        _load_registry_model_file(candidate_path, estimator_type=resolved_type)

    entry = {
        "model_path": model_path,
        "feature_columns": columns,
        "horizon": horizon,
        "estimator_type": resolved_type,
        "objective": resolved_objective,
        "evidence_grade": grade,
        "validation": validation or {},
        "trained_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }

    # Tracks whether the previous booster is sitting in ``backup_path`` and has
    # NOT yet been restored. It stays True only when a restore attempt itself
    # failed, in which case the backup file is deliberately kept on disk so the
    # previous artifact can be recovered by hand.
    backup_pending_restore = False
    installed_fresh_model = False
    try:
        # The lock covers the whole read-modify-write of registry.json AND the
        # booster swap: concurrent trainers must see either the complete old
        # pair or the complete new pair, never a half-applied role entry.
        with _registry_lock(directory):
            # Read the existing registry BEFORE touching the model file: a
            # corrupt registry must fail the call without leaving an orphan
            # artifact behind.
            registry = _read_registry_entries(registry_path)

            save_fn(staged_path)
            _fsync_file(staged_path)
            if os.path.getsize(staged_path) < _MIN_ARTIFACT_BYTES:
                raise ModelArtifactError(
                    f"Model artifact for role '{role}' was not written correctly."
                )
            _validate_candidate(staged_path)

            if os.path.exists(model_path):
                os.replace(model_path, backup_path)
                backup_pending_restore = True
            try:
                os.replace(staged_path, model_path)
                installed_fresh_model = True
                _fsync_directory(directory)
                if os.path.getsize(model_path) < _MIN_ARTIFACT_BYTES:
                    raise ModelArtifactError(
                        f"Model artifact for role '{role}' was not written correctly."
                    )
                # Replace the role wholesale: never merge a stale entry into a
                # hybrid.
                registry[role] = entry
                _atomic_write_text(registry_path, json.dumps(registry, indent=2))
            except BaseException as exc:
                # The booster and registry.json must stay a consistent PAIR. A
                # new booster behind old feature_columns would make every live
                # prediction feature-shifted, so the previous artifact is put
                # back before the failure is reported.
                if backup_pending_restore:
                    with contextlib.suppress(OSError):
                        os.replace(backup_path, model_path)
                        backup_pending_restore = False
                elif installed_fresh_model:
                    # First registration of this role: leave no orphan booster
                    # that no registry entry points at.
                    with contextlib.suppress(OSError):
                        os.unlink(model_path)
                installed_fresh_model = False
                _fsync_directory(directory)
                raise ModelArtifactError(
                    f"Could not register role '{role}': registry update failed "
                    f"({type(exc).__name__}: {exc}). The previous artifact state "
                    "was restored; no half-registered role was left behind."
                ) from exc
            # Committed pair: the previous booster is no longer needed.
            backup_pending_restore = False
    finally:
        # Never leave staging debris behind, on success or failure.
        with contextlib.suppress(OSError):
            os.unlink(staged_path)
        # Keep the backup only if restoring it failed (manual recovery).
        if not backup_pending_restore:
            with contextlib.suppress(OSError):
                os.unlink(backup_path)

    print(f"[model_io] Saved '{role}' artifact -> {model_path}")
    return model_path
