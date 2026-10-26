"""SPEC-W1-06 (model_io part): regressor/classifier serialization, verification
and fail-closed dispatch.

Before this, ``src/model_io`` always reconstructed an ``XGBClassifier``, so the
``expected_return`` regressor was deserialized with the wrong objective and the
live loop silently traded a model that was not the registered one. These tests
pin the estimator contract end to end: save -> on-disk booster -> registry.json
-> verify -> load -> predict.
"""

from __future__ import annotations

import dataclasses
import json
import os

import numpy as np
import pandas as pd
import pytest
from xgboost import XGBClassifier, XGBRegressor

from src.model_io import (
    ModelArtifactError,
    ModelRegistry,
    _ROLE_ESTIMATOR_CONTRACT,
    save_registry_artifact,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _synthetic_features(rows: int = 48) -> pd.DataFrame:
    rng = np.random.default_rng(17)
    return pd.DataFrame(
        {"feat_a": rng.normal(size=rows), "feat_b": rng.normal(size=rows)},
        index=[f"S{i:03d}" for i in range(rows)],
    )


def _trained_regressor() -> tuple[XGBRegressor, pd.DataFrame]:
    features = _synthetic_features()
    target = 0.01 * features["feat_a"] - 0.02 * features["feat_b"]
    model = XGBRegressor(
        n_estimators=6, max_depth=2, learning_rate=0.1, objective="reg:squarederror"
    )
    model.fit(features, target)
    return model, features


def _trained_classifier() -> tuple[XGBClassifier, pd.DataFrame]:
    features = _synthetic_features()
    labels = (features["feat_a"] + features["feat_b"] > 0).astype(int)
    model = XGBClassifier(
        n_estimators=6, max_depth=2, learning_rate=0.1, objective="binary:logistic"
    )
    model.fit(features, labels)
    return model, features


def _save_role(
    directory,
    role: str,
    model,
    feature_columns,
    *,
    validation: dict | None = None,
    **kwargs,
) -> str:
    return save_registry_artifact(
        role,
        model,
        feature_columns=tuple(feature_columns),
        registry_dir=str(directory),
        validation=validation or {"evidence_grade": "performance"},
        **kwargs,
    )


def _registry_entry(directory, role: str) -> dict:
    raw = json.loads((directory / "registry.json").read_text(encoding="utf-8"))
    return raw[role]


def _rewrite_registry(directory, mutate) -> None:
    path = directory / "registry.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    mutate(raw)
    path.write_text(json.dumps(raw, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Round trips (I1 / I2 / I3)
# ---------------------------------------------------------------------------


def test_regressor_round_trip_numerical_equality(tmp_path) -> None:
    model, features = _trained_regressor()
    before = model.predict(features)

    path = _save_role(tmp_path, "expected_return", model, features.columns)
    assert path == str(tmp_path / "expected_return.json")

    registry = ModelRegistry(registry_dir=str(tmp_path))
    artifact = registry.artifact("expected_return")
    assert artifact.estimator_type == "regressor"
    assert artifact.objective == "reg:squarederror"
    registry.verify(("expected_return",))

    after = registry.predict("expected_return", features)
    # Float32 XGBoost tolerance: a reloaded booster must be numerically identical.
    np.testing.assert_allclose(after.to_numpy(), before, rtol=0, atol=1e-9)
    # A regressor must expose continuous values, never hard {0,1} labels.
    assert not set(np.unique(after.to_numpy())) <= {0.0, 1.0}
    assert np.isfinite(after.to_numpy()).all()


def test_classifier_round_trip_preserves_probabilities(tmp_path) -> None:
    model, features = _trained_classifier()
    before = model.predict_proba(features)[:, 1]

    _save_role(tmp_path, "regime", model, features.columns)

    registry = ModelRegistry(registry_dir=str(tmp_path))
    artifact = registry.artifact("regime")
    assert artifact.estimator_type == "classifier"
    assert artifact.objective == "binary:logistic"
    registry.verify(("regime",))

    wrapped = registry.load("regime")
    after = registry.predict("regime", features)
    np.testing.assert_allclose(after.to_numpy(), before, rtol=0, atol=1e-9)
    # predict() must surface probabilities, not clipped {0,1} labels.
    assert ((after.to_numpy() > 0.0) & (after.to_numpy() < 1.0)).any()
    assert not set(np.unique(after.to_numpy())) <= {0.0, 1.0}
    # predict_proba() stays available for classifier roles.
    exposed = wrapped.predict_proba(features)
    np.testing.assert_allclose(exposed.to_numpy(), before, rtol=0, atol=1e-9)


def test_save_infers_estimator_type_and_objective_from_model_object(tmp_path) -> None:
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)

    entry = _registry_entry(tmp_path, "expected_return")
    assert entry["estimator_type"] == "regressor"
    assert entry["objective"] == "reg:squarederror"
    # SPEC-W1-06 schema: evidence_grade at top level as well as in validation.
    assert entry["evidence_grade"] == "performance"

    classifier, cls_features = _trained_classifier()
    _save_role(tmp_path, "tactical", classifier, cls_features.columns)
    entry = _registry_entry(tmp_path, "tactical")
    assert entry["estimator_type"] == "classifier"
    assert entry["objective"] == "binary:logistic"


def test_register_infers_type_for_real_models_and_doubles() -> None:
    class _EchoModel:
        def predict(self, x: pd.DataFrame):
            return x.iloc[:, 0].to_numpy()

    registry = ModelRegistry(registry_dir="does/not/exist")
    regressor, features = _trained_regressor()
    registry.register("expected_return", regressor, feature_columns=tuple(features.columns))
    art = registry.artifact("expected_return")
    assert art.estimator_type == "regressor"
    assert art.objective == "reg:squarederror"

    classifier, cls_features = _trained_classifier()
    registry.register("regime", classifier, feature_columns=tuple(cls_features.columns))
    art = registry.artifact("regime")
    assert art.estimator_type == "classifier"
    assert art.objective == "binary:logistic"

    # A lightweight double falls back to the role contract instead of guessing.
    registry.register("tactical", _EchoModel(), feature_columns=("a", "b"))
    art = registry.artifact("tactical")
    assert art.estimator_type == "classifier"
    assert art.objective == "binary:logistic"
    registry.verify(("expected_return", "regime", "tactical"))


# ---------------------------------------------------------------------------
# Metadata contract (I4): required fields, unknown roles, corrupt registry
# ---------------------------------------------------------------------------


def test_missing_estimator_type_is_rejected(tmp_path) -> None:
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)

    def _drop(raw):
        raw["expected_return"].pop("estimator_type")

    _rewrite_registry(tmp_path, _drop)

    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path))
    message = str(exc.value)
    assert "estimator_type" in message
    assert "expected_return" in message
    # Actionable: names the file and the remedy.
    assert "registry.json" in message
    assert "Remedy" in message


def test_missing_objective_is_rejected(tmp_path) -> None:
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)
    _rewrite_registry(tmp_path, lambda raw: raw["expected_return"].pop("objective"))

    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path))
    assert "objective" in str(exc.value)


def test_unknown_estimator_type_is_rejected(tmp_path) -> None:
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)
    _rewrite_registry(
        tmp_path,
        lambda raw: raw["expected_return"].update({"estimator_type": "ranker"}),
    )

    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path))
    assert "ranker" in str(exc.value)


def test_verify_rejects_role_estimator_mismatch(tmp_path) -> None:
    """A classifier declared for the regressor role is refused on EVERY path.

    SPEC-W1-06 I1: opening the registry already fails (strongest), and a
    registry object whose in-memory artifact was tampered with is still refused
    by ``verify``/``load``/``predict`` -- so neither route can produce a model
    that violates the pinned role↔estimator contract.
    """
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)
    _rewrite_registry(
        tmp_path,
        lambda raw: raw["expected_return"].update(
            {"estimator_type": "classifier", "objective": "binary:logistic"}
        ),
    )

    # 1) registry.json itself is rejected before any model can be constructed.
    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path))
    message = str(exc.value)
    assert "expected_return" in message
    assert "regressor" in message
    assert "classifier" in message

    # 2) An artifact mutated in memory (the only way to reach verify() with a
    #    mismatch once registry.json is validated) never verifies or loads.
    _rewrite_registry(
        tmp_path,
        lambda raw: raw["expected_return"].update(
            {"estimator_type": "regressor", "objective": "reg:squarederror"}
        ),
    )
    registry = ModelRegistry(registry_dir=str(tmp_path))
    registry._artifacts["expected_return"] = dataclasses.replace(
        registry.artifact("expected_return"),
        estimator_type="classifier",
        objective="binary:logistic",
    )
    with pytest.raises(ModelArtifactError) as exc:
        registry.verify(("expected_return",))
    message = str(exc.value)
    assert "expected_return" in message
    assert "regressor" in message
    assert "classifier" in message

    with pytest.raises(ModelArtifactError) as exc:
        registry.load("expected_return")
    assert "expected_return" in str(exc.value)

    with pytest.raises(ModelArtifactError):
        registry.predict("expected_return", features)


def test_verify_rejects_empty_objective(tmp_path) -> None:
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)

    # A blank objective in registry.json is rejected while loading metadata...
    _rewrite_registry(
        tmp_path, lambda raw: raw["expected_return"].update({"objective": "  "})
    )
    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path))
    assert "objective" in str(exc.value)

    # ...and an in-memory artifact with a blank objective never verifies either.
    _rewrite_registry(
        tmp_path,
        lambda raw: raw["expected_return"].update({"objective": "reg:squarederror"}),
    )
    registry = ModelRegistry(registry_dir=str(tmp_path))
    registry._artifacts["expected_return"] = dataclasses.replace(
        registry.artifact("expected_return"), objective=""
    )
    with pytest.raises(ModelArtifactError) as exc:
        registry.verify(("expected_return",))
    assert "objective" in str(exc.value)


def test_unknown_role_is_rejected(tmp_path) -> None:
    """A role outside ``_ROLE_ESTIMATOR_CONTRACT`` can never be verified/loaded.

    The artifact is injected in memory here, because a registry.json entry for
    such a role is already refused when the registry is opened (see
    ``test_unknown_role_entry_in_registry_json_is_rejected_at_open``).
    """
    model, features = _trained_regressor()
    path = _save_role(tmp_path, "expected_return", model, features.columns)
    registry = ModelRegistry(registry_dir=str(tmp_path))
    registry._artifacts["mystery_role"] = dataclasses.replace(
        registry.artifact("expected_return"), role="mystery_role", model_path=path
    )

    with pytest.raises(ModelArtifactError) as exc:
        registry.verify(("mystery_role",))
    assert "mystery_role" in str(exc.value)
    assert "contract" in str(exc.value)

    with pytest.raises(ModelArtifactError) as exc:
        registry.load("mystery_role")
    message = str(exc.value)
    assert "mystery_role" in message
    assert "contract" in message


# NOTE: entries for roles outside ``_ROLE_ESTIMATOR_CONTRACT`` are rejected while
# registry.json is read (strengthened ``_load_metadata``), so this test pins the
# fail-closed-at-open behaviour of a hand-written/extended registry.
def test_unknown_role_entry_in_registry_json_is_rejected_at_open(tmp_path) -> None:
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)
    _rewrite_registry(
        tmp_path,
        lambda raw: raw.update(
            {
                "mystery_role": {
                    "model_path": raw["expected_return"]["model_path"],
                    "feature_columns": raw["expected_return"]["feature_columns"],
                    "horizon": "interday",
                    "estimator_type": "regressor",
                    "objective": "reg:squarederror",
                    "validation": {},
                    "trained_at": "2026-01-01T00:00:00+00:00",
                }
            }
        ),
    )

    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path))
    message = str(exc.value)
    assert "mystery_role" in message
    assert "contract" in message


def test_corrupt_registry_json_raises_with_remedy(tmp_path) -> None:
    (tmp_path / "registry.json").write_text('{"expected_return": {', encoding="utf-8")
    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path))
    message = str(exc.value)
    assert "registry.json" in message
    assert "corrupt" in message
    assert "Remedy" in message


# ---------------------------------------------------------------------------
# Fail-closed artifact dispatch (I1 / negative-adversarial)
# ---------------------------------------------------------------------------


def test_regressor_booster_cannot_be_loaded_as_classifier(tmp_path) -> None:
    """A ``reg:squarederror`` booster behind a classifier entry fails at load."""
    model, features = _trained_regressor()

    # The writer refuses to persist such a mismatch in the first place...
    with pytest.raises(ModelArtifactError):
        _save_role(
            tmp_path / "writer",
            "regime",
            model,
            features.columns,
            estimator_type="classifier",
        )

    # ...and a hand-written registry (a writer bug, or a hand-edited file) is
    # caught by verify()/load() rather than at predict time.
    model_path = tmp_path / "regime.json"
    model.save_model(str(model_path))
    stored = json.loads(model_path.read_text(encoding="utf-8"))
    assert stored["learner"]["objective"]["name"] == "reg:squarederror"

    (tmp_path / "registry.json").write_text(
        json.dumps(
            {
                "regime": {
                    "model_path": str(model_path),
                    "feature_columns": list(features.columns),
                    "horizon": "interday",
                    "estimator_type": "classifier",
                    "objective": "binary:logistic",
                    "validation": {},
                    "trained_at": "2026-01-01T00:00:00+00:00",
                }
            }
        ),
        encoding="utf-8",
    )
    registry = ModelRegistry(registry_dir=str(tmp_path))

    with pytest.raises(ModelArtifactError) as exc:
        registry.verify(("regime",))
    assert "reg:squarederror" in str(exc.value)

    with pytest.raises(ModelArtifactError) as exc:
        registry.load("regime")
    assert "reg:squarederror" in str(exc.value)


def test_classifier_booster_cannot_be_loaded_as_regressor(tmp_path) -> None:
    """A ``binary:logistic`` booster behind the regressor role fails at load.

    The metadata is self-consistent here (``expected_return`` really is pinned to
    ``regressor``), so this pins the SECOND, independent check: the on-disk
    booster's own objective must agree with the declared estimator type.
    """
    model, features = _trained_classifier()
    model_path = tmp_path / "expected_return.json"
    model.save_model(str(model_path))
    stored = json.loads(model_path.read_text(encoding="utf-8"))
    assert stored["learner"]["objective"]["name"] == "binary:logistic"

    # The writer refuses to persist such a mismatch in the first place...
    with pytest.raises(ModelArtifactError):
        _save_role(
            tmp_path / "writer",
            "expected_return",
            model,
            features.columns,
        )

    # ...and a hand-written registry (writer bug or hand-edited file) is caught
    # at load time, before any category label can reach the strategist.
    (tmp_path / "registry.json").write_text(
        json.dumps(
            {
                "expected_return": {
                    "model_path": str(model_path),
                    "feature_columns": list(features.columns),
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
    registry = ModelRegistry(registry_dir=str(tmp_path))

    with pytest.raises(ModelArtifactError) as exc:
        registry.load("expected_return")
    assert "binary:logistic" in str(exc.value)

    with pytest.raises(ModelArtifactError) as exc:
        registry.verify(("expected_return",))
    assert "binary:logistic" in str(exc.value)


def test_load_and_predict_reject_role_estimator_mismatch_even_with_valid_classifier_booster(
    tmp_path, monkeypatch
) -> None:
    """SPEC-W1-06 I1 on the path that used to have NO guard.

    The booster on disk is a perfectly valid ``XGBClassifier`` and registry.json
    is internally consistent (``estimator_type='classifier'`` +
    ``objective='binary:logistic'``) -- the ONLY thing wrong is that it is
    registered under ``expected_return``, whose pinned estimator is a regressor.
    ``load()`` used to dispatch purely on ``art.estimator_type``, so a caller
    that never called ``verify()`` received hard {0,1} labels where the
    strategist expects a return.

    Pinned here:
      1. a registry.json carrying that entry is refused when it is read;
      2. if such an artifact reaches a live ``ModelRegistry`` object by any
         other route (in-memory mutation, a future code path), ``load()`` and
         ``predict()`` refuse it ON THEIR OWN -- ``verify()`` is never called
         and the booster is never even read from disk.
    """
    classifier, cls_features = _trained_classifier()
    booster_path = tmp_path / "expected_return.json"
    classifier.save_model(str(booster_path))
    stored = json.loads(booster_path.read_text(encoding="utf-8"))
    assert stored["learner"]["objective"]["name"] == "binary:logistic"

    mismatch_entry = {
        "model_path": str(booster_path),
        "feature_columns": list(cls_features.columns),
        "horizon": "interday",
        "estimator_type": "classifier",
        "objective": "binary:logistic",
        "validation": {},
        "trained_at": "2026-01-01T00:00:00+00:00",
    }

    # 1) The mismatched registry.json is rejected as soon as it is read.
    mismatch_dir = tmp_path / "mismatch"
    mismatch_dir.mkdir()
    (mismatch_dir / "registry.json").write_text(
        json.dumps({"expected_return": mismatch_entry}), encoding="utf-8"
    )
    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(mismatch_dir))
    message = str(exc.value)
    assert "expected_return" in message
    assert "regressor" in message  # expected estimator type
    assert "classifier" in message  # actual estimator type
    assert "Remedy" in message

    # 2) load()/predict() guard the contract independently of verify().
    good_dir = tmp_path / "good"
    good_dir.mkdir()
    regressor, features = _trained_regressor()
    _save_role(good_dir, "expected_return", regressor, features.columns)

    fresh_registry = ModelRegistry(registry_dir=str(good_dir))
    cached_registry = ModelRegistry(registry_dir=str(good_dir))
    cached_registry.load("expected_return")  # populate the _loaded cache

    def _forbidden_verify(*_args, **_kwargs):
        raise AssertionError("verify() must never be required by load()/predict()")

    for registry in (fresh_registry, cached_registry):
        registry._artifacts["expected_return"] = dataclasses.replace(
            registry.artifact("expected_return"),
            model_path=str(booster_path),
            feature_columns=tuple(cls_features.columns),
            estimator_type="classifier",
            objective="binary:logistic",
        )
        registry.verify = _forbidden_verify  # type: ignore[method-assign]

    booster_reads: list[tuple] = []

    def _record_booster_read(*args, **kwargs):
        booster_reads.append((args, kwargs))
        raise AssertionError("a contract mismatch must be caught BEFORE loading")

    monkeypatch.setattr("src.model_io._load_registry_model_file", _record_booster_read)

    for registry in (fresh_registry, cached_registry):
        with pytest.raises(ModelArtifactError) as exc:
            registry.load("expected_return")
        message = str(exc.value)
        assert "expected_return" in message
        assert "regressor" in message
        assert "classifier" in message

        with pytest.raises(ModelArtifactError) as exc:
            registry.predict("expected_return", cls_features)
        assert "expected_return" in str(exc.value)

    assert booster_reads == []


def test_truncated_artifact_fails_closed_in_verify_and_load(tmp_path) -> None:
    model, features = _trained_regressor()
    path = _save_role(tmp_path, "expected_return", model, features.columns)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write('{"learner": {"objective": {"name": "reg:squarederror"')  # truncated

    registry = ModelRegistry(registry_dir=str(tmp_path))
    with pytest.raises(ModelArtifactError) as exc:
        registry.verify(("expected_return",))
    assert "JSON" in str(exc.value) or "readable" in str(exc.value)

    with pytest.raises(ModelArtifactError):
        registry.load("expected_return")


def test_missing_and_empty_artifacts_fail_closed(tmp_path) -> None:
    model, features = _trained_regressor()
    path = _save_role(tmp_path, "expected_return", model, features.columns)

    os.unlink(path)
    registry = ModelRegistry(registry_dir=str(tmp_path))
    with pytest.raises(ModelArtifactError) as exc:
        registry.verify(("expected_return",))
    assert "MISSING" in str(exc.value)

    (tmp_path / "expected_return.json").write_text("0", encoding="utf-8")
    with pytest.raises(ModelArtifactError) as exc:
        ModelRegistry(registry_dir=str(tmp_path)).verify(("expected_return",))
    assert "EMPTY" in str(exc.value) or "placeholder" in str(exc.value)


def test_verify_never_rewrites_registry_json(tmp_path) -> None:
    model, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", model, features.columns)
    registry_path = tmp_path / "registry.json"
    before_bytes = registry_path.read_bytes()
    before_stat = registry_path.stat()

    registry = ModelRegistry(registry_dir=str(tmp_path))
    registry.verify(("expected_return",))
    registry.predict("expected_return", features)

    assert registry_path.read_bytes() == before_bytes
    assert registry_path.stat().st_mtime_ns == before_stat.st_mtime_ns


# ---------------------------------------------------------------------------
# save_registry_artifact contract
# ---------------------------------------------------------------------------


def test_save_rejects_unknown_role(tmp_path) -> None:
    model, features = _trained_regressor()
    with pytest.raises(ModelArtifactError) as exc:
        _save_role(tmp_path, "mystery_role", model, features.columns)
    assert "mystery_role" in str(exc.value)
    assert not (tmp_path / "registry.json").exists()


def test_save_requires_explicit_type_when_ambiguous(tmp_path) -> None:
    class _OpaqueModel:
        def save_model(self, path: str) -> None:  # pragma: no cover - never reached
            raise AssertionError("must not be called")

    # 'legacy_direction' has no pinned estimator family and the object is not an
    # XGBoost model, so the call is ambiguous and must not guess.
    with pytest.raises(ModelArtifactError) as exc:
        _save_role(tmp_path, "legacy_direction", _OpaqueModel(), ("a", "b"))
    assert "Cannot infer estimator_type" in str(exc.value)
    assert not (tmp_path / "registry.json").exists()


def test_save_rejects_objective_family_mismatch(tmp_path) -> None:
    model, features = _trained_regressor()
    with pytest.raises(ModelArtifactError) as exc:
        _save_role(
            tmp_path,
            "expected_return",
            model,
            features.columns,
            estimator_type="regressor",
            objective="binary:logistic",
        )
    assert "classifier" in str(exc.value)
    assert not (tmp_path / "registry.json").exists()


def test_save_rejects_role_declared_type_conflict(tmp_path) -> None:
    model, features = _trained_regressor()
    with pytest.raises(ModelArtifactError) as exc:
        save_registry_artifact(
            "expected_return",
            model,
            feature_columns=tuple(features.columns),
            registry_dir=str(tmp_path),
            validation={"evidence_grade": "performance"},
            estimator_type="classifier",
            objective="binary:logistic",
        )
    assert "expected_return" in str(exc.value)


def test_save_replaces_role_wholesale_never_merges(tmp_path) -> None:
    regressor, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", regressor, features.columns)
    first = _registry_entry(tmp_path, "expected_return")

    # Re-register the same role with different metadata: the entry must be
    # replaced, not merged into an invalid hybrid.
    classifier, cls_features = _trained_classifier()
    _save_role(tmp_path, "tactical", classifier, cls_features.columns)
    _save_role(
        tmp_path,
        "expected_return",
        regressor,
        ("feat_a",),
        validation={"evidence_grade": "ic_only"},
        allow_ic_only=True,
    )
    second = _registry_entry(tmp_path, "expected_return")

    assert second["feature_columns"] == ["feat_a"]
    assert second["evidence_grade"] == "ic_only"
    assert second["estimator_type"] == "regressor"
    assert second["model_path"] == first["model_path"]
    assert "tactical" in json.loads(
        (tmp_path / "registry.json").read_text(encoding="utf-8")
    )


def _crash_on_registry_replace(monkeypatch) -> None:
    """Simulate an interruption exactly when registry.json is replaced."""
    real_replace = os.replace

    def _crash(src, dst):
        if str(dst).endswith("registry.json"):
            raise OSError("simulated crash during registry rename")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _crash)


def _debris(directory) -> list[str]:
    """Staging/backup files that must never survive a finished call."""
    return sorted(
        path.name
        for path in directory.iterdir()
        if ".tmp." in path.name or ".bak." in path.name
    )


def test_registry_write_is_atomic_when_interrupted(tmp_path, monkeypatch) -> None:
    """An interrupted first registration leaves no half-applied state."""
    regressor, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", regressor, features.columns)
    registry_path = tmp_path / "registry.json"
    before = registry_path.read_text(encoding="utf-8")

    _crash_on_registry_replace(monkeypatch)

    classifier, cls_features = _trained_classifier()
    with pytest.raises(ModelArtifactError, match="simulated crash"):
        _save_role(tmp_path, "tactical", classifier, cls_features.columns)

    assert registry_path.read_text(encoding="utf-8") == before
    # The role was never registered, so its booster must not be left orphaned
    # (nothing would point at it), and no staging/backup debris may survive.
    assert not (tmp_path / "tactical.json").exists()
    assert _debris(tmp_path) == []


def test_interrupted_reregistration_restores_booster_and_columns(
    tmp_path, monkeypatch
) -> None:
    """A failed same-role re-registration keeps the OLD booster + OLD columns.

    The booster and ``registry.json``'s ``feature_columns`` are ONE contract. If
    the registry cannot be replaced after the new booster is staged, leaving the
    new booster in place behind the old column list would make every live
    prediction feature-shifted (or crash) -- so the previous artifact must be
    restored as a consistent, still-usable pair.
    """
    old_model, old_features = _trained_regressor()
    _save_role(tmp_path, "expected_return", old_model, old_features.columns)
    model_path = tmp_path / "expected_return.json"
    registry_path = tmp_path / "registry.json"
    before_booster = model_path.read_bytes()
    before_columns = _registry_entry(tmp_path, "expected_return")["feature_columns"]
    before_registry = registry_path.read_text(encoding="utf-8")

    # The replacement is a genuinely different artifact (one feature only), so a
    # leaked swap is observable rather than cosmetic.
    new_features = old_features[["feat_a"]]
    replacement = XGBRegressor(
        n_estimators=20, max_depth=4, learning_rate=0.2, objective="reg:squarederror"
    )
    replacement.fit(new_features, -0.05 * new_features["feat_a"])

    _crash_on_registry_replace(monkeypatch)
    with pytest.raises(ModelArtifactError, match="simulated crash"):
        _save_role(tmp_path, "expected_return", replacement, ("feat_a",))
    monkeypatch.undo()

    # Registry AND booster are byte-identical to the pre-call state.
    assert registry_path.read_text(encoding="utf-8") == before_registry
    assert model_path.read_bytes() == before_booster
    assert _registry_entry(tmp_path, "expected_return")["feature_columns"] == (
        before_columns
    )
    assert _debris(tmp_path) == []

    # ...and the pair still verifies and predicts with the OLD columns.
    registry = ModelRegistry(registry_dir=str(tmp_path))
    registry.verify(("expected_return",))
    reloaded = registry.predict("expected_return", old_features)
    np.testing.assert_allclose(
        reloaded.to_numpy(), old_model.predict(old_features), rtol=0, atol=1e-9
    )
    # The replacement's 1-column contract is NOT what the registry advertises.
    assert registry.artifact("expected_return").feature_columns == tuple(before_columns)


def test_concurrent_writers_do_not_corrupt_the_registry(tmp_path) -> None:
    """Parallel registrations serialise on the lock: no lost role entries.

    Without an exclusive lock around the registry read-modify-write, two
    trainers finishing at the same time race and one role silently disappears
    from registry.json (or the JSON is torn). Repeated saves of the SAME role
    are included so same-role contention is exercised too.
    """
    from concurrent.futures import ThreadPoolExecutor

    regressor, features = _trained_regressor()
    classifier, cls_features = _trained_classifier()
    jobs = []
    for repeat in range(3):
        jobs.append(("expected_return", regressor, features.columns))
        for role in ("up_direction", "regime", "tactical"):
            jobs.append((role, classifier, cls_features.columns))

    def _register(job):
        role, model, columns = job
        return _save_role(tmp_path, role, model, columns)

    with ThreadPoolExecutor(max_workers=8) as pool:
        saved = list(pool.map(_register, jobs))

    assert len(saved) == len(jobs)
    raw = json.loads((tmp_path / "registry.json").read_text(encoding="utf-8"))
    assert set(raw) == {"expected_return", "up_direction", "regime", "tactical"}
    for role, entry in raw.items():
        assert entry["feature_columns"] == list(
            features.columns if role == "expected_return" else cls_features.columns
        )
        assert entry["evidence_grade"] == "performance"
        assert os.path.exists(entry["model_path"])

    registry = ModelRegistry(registry_dir=str(tmp_path))
    registry.verify(tuple(raw))
    # Every role still predicts from its own booster after the concurrent storm.
    assert registry.predict("expected_return", features).shape == (len(features),)
    for role in ("up_direction", "regime", "tactical"):
        assert registry.predict(role, cls_features).shape == (len(cls_features),)
    assert _debris(tmp_path) == []


def test_save_refuses_to_rebuild_a_corrupt_registry(tmp_path) -> None:
    regressor, features = _trained_regressor()
    _save_role(tmp_path, "expected_return", regressor, features.columns)
    registry_path = tmp_path / "registry.json"
    corrupt = '{"expected_return": {"model_path": '
    registry_path.write_text(corrupt, encoding="utf-8")

    classifier, cls_features = _trained_classifier()
    with pytest.raises(ModelArtifactError) as exc:
        _save_role(tmp_path, "tactical", classifier, cls_features.columns)
    assert "corrupt" in str(exc.value)
    # The broken file is preserved for inspection, not silently overwritten,
    # and no orphan model artifact is left behind for the failed role.
    assert registry_path.read_text(encoding="utf-8") == corrupt
    assert not (tmp_path / "tactical.json").exists()
    assert _debris(tmp_path) == []


def test_save_rejects_unusable_feature_columns(tmp_path) -> None:
    """The ordered column list is the live contract: it cannot be empty/dup'd."""
    regressor, features = _trained_regressor()
    for bad in ([], ("feat_a", "feat_a"), ("feat_a", "  ")):
        with pytest.raises(ModelArtifactError) as exc:
            _save_role(tmp_path, "expected_return", regressor, bad)
        assert "feature_columns" in str(exc.value)
    assert not (tmp_path / "registry.json").exists()
    assert not (tmp_path / "expected_return.json").exists()


def test_role_estimator_contract_is_pinned() -> None:
    assert _ROLE_ESTIMATOR_CONTRACT == {
        "expected_return": "regressor",
        "up_direction": "classifier",
        "regime": "classifier",
        "tactical": "classifier",
    }
