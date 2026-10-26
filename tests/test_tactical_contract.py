"""SPEC-W1-07 (D3) -- live model-role contract at the executor boundary.

Required-role tests:

* ``tests/test_tactical_contract.py::test_required_roles_is_expected_return_only``
  -- ``_REQUIRED_LIVE_MODEL_ROLES == ("expected_return",)`` and ``"regime"`` is
  declared deterministic (never a required artifact).
* ``tests/test_tactical_contract.py::test_executor_init_raises_on_missing_role``
  -- constructing ``TacticalExecutor`` with an invalid/empty registry raises
  immediately (invariant I7), i.e. BEFORE any capital can be reached.

Adversarial additions: registries without ``verify`` (refused), an injected
registry that overrides the strategist's, the strategist-registry fallback, and
the mid-run re-verification path that must stay available after startup.

Fail-closed cases (reviewer findings): a MISSING registry (``model_registry=None``
and no strategist registry) and a registry without a callable ``verify()`` are
both refused at construction, and ``_model_artifacts_valid()`` reports ``False``
-- never ``True`` -- when the registry is cleared or degraded mid-run.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import src.tactical_executor as tactical_executor
from src.model_io import ModelArtifactError
from src.tactical_executor import (
    DETERMINISTIC_ROLE_CONTRACT,
    REQUIRED_LIVE_MODEL_ROLES,
    TacticalExecutor,
    _REQUIRED_LIVE_MODEL_ROLES,
)

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


class _RecordingRegistry:
    """Registry double that records the roles it was asked to verify."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail = fail

    def verify(self, required_roles) -> None:
        self.calls.append(tuple(required_roles))
        if self.fail:
            raise ModelArtifactError(
                "Trained model artifacts are not ready:\n"
                "  - Required model role is MISSING: 'expected_return'\n"
                "  >> Run `python train_dual.py`."
            )


class _RegistryWithoutVerify:
    """A duck-typed registry exposing no ``verify`` method at all."""


class _StrategistDouble:
    def __init__(self, model_registry=None) -> None:
        self.model_registry = model_registry

    def generate_allocation(self, *, as_of):  # pragma: no cover - never called
        raise AssertionError("allocation must not be requested during construction")


def _executor(*, strategist=None, model_registry=None, **kwargs) -> TacticalExecutor:
    return TacticalExecutor(
        strategist=strategist,
        portfolio_manager=None,
        feature_store=None,
        risk_machine=None,
        broker=None,
        model_registry=model_registry,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Constants / declared contract
# ---------------------------------------------------------------------------

def test_required_roles_is_expected_return_only() -> None:
    assert REQUIRED_LIVE_MODEL_ROLES == ("expected_return",)
    assert _REQUIRED_LIVE_MODEL_ROLES == ("expected_return",)
    assert "regime" in DETERMINISTIC_ROLE_CONTRACT
    assert DETERMINISTIC_ROLE_CONTRACT == {
        "regime": "deterministic: src/strategist.py _classify_regime(features); no artifact"
    }
    # `regime` must be actively declared as deterministic, never implicitly
    # required by the artifact contract.
    assert "regime" not in REQUIRED_LIVE_MODEL_ROLES


def test_deterministic_role_contract_matches_strategist_source_of_truth() -> None:
    from src import strategist as strategist_module

    assert (
        tactical_executor.DETERMINISTIC_ROLE_CONTRACT
        == strategist_module.DETERMINISTIC_ROLE_CONTRACT
    )


def test_module_docstring_documents_deterministic_regime() -> None:
    docstring = tactical_executor.__doc__ or ""
    assert "DETERMINISTIC_ROLE_CONTRACT" in docstring
    assert "_classify_regime" in docstring
    assert "expected_return" in docstring


# ---------------------------------------------------------------------------
# Construction-time verification (invariant I7)
# ---------------------------------------------------------------------------

def test_executor_init_raises_on_missing_role() -> None:
    registry = _RecordingRegistry(fail=True)

    with pytest.raises(ModelArtifactError) as excinfo:
        _executor(model_registry=registry)

    assert "expected_return" in str(excinfo.value)
    # The contract was actually checked, and only for the model-backed role.
    assert registry.calls == [("expected_return",)]


def test_executor_init_verifies_expected_return_role_only() -> None:
    registry = _RecordingRegistry()

    _executor(model_registry=registry)

    assert registry.calls == [("expected_return",)]


def test_executor_init_uses_strategist_registry_when_not_injected() -> None:
    registry = _RecordingRegistry(fail=True)
    strategist = _StrategistDouble(model_registry=registry)

    with pytest.raises(ModelArtifactError):
        _executor(strategist=strategist)

    assert registry.calls == [("expected_return",)]


def test_explicit_registry_overrides_strategist_registry() -> None:
    injected = _RecordingRegistry()
    strategist_registry = _RecordingRegistry(fail=True)
    strategist = _StrategistDouble(model_registry=strategist_registry)

    executor = _executor(strategist=strategist, model_registry=injected)

    assert injected.calls == [("expected_return",)]
    assert strategist_registry.calls == []  # the strategist registry is unused
    assert executor.model_registry is injected


def test_executor_init_without_any_registry_is_refused() -> None:
    # No research/backtest escape hatch: an executor with no registry cannot
    # prove the required roles, so construction must fail closed (reviewer gap).
    with pytest.raises(ModelArtifactError) as excinfo:
        _executor(strategist=_StrategistDouble(model_registry=None))

    message = str(excinfo.value)
    assert "model_registry" in message
    assert "verify()" in message


def test_executor_init_without_strategist_or_registry_is_refused() -> None:
    with pytest.raises(ModelArtifactError):
        _executor(strategist=None, model_registry=None)


def test_registry_without_verify_method_is_refused() -> None:
    # A duck-typed object that cannot verify anything is not a registry.
    with pytest.raises(ModelArtifactError) as excinfo:
        _executor(model_registry=_RegistryWithoutVerify())

    assert "verify()" in str(excinfo.value)


def test_non_callable_verify_attribute_is_refused() -> None:
    registry = SimpleNamespace(verify="not-callable")

    with pytest.raises(ModelArtifactError):
        _executor(model_registry=registry)


def test_construction_failure_leaves_no_executor_and_no_side_effects() -> None:
    registry = _RecordingRegistry(fail=True)

    with pytest.raises(ModelArtifactError):
        _executor(model_registry=registry)

    # The verification happened exactly once, at construction: no retry loop
    # that could race a broker connection.
    assert registry.calls == [("expected_return",)]


def test_verify_runs_once_at_construction_not_per_call() -> None:
    registry = _RecordingRegistry()
    _executor(model_registry=registry)
    assert len(registry.calls) == 1


# ---------------------------------------------------------------------------
# Mid-run verification must remain available (`_model_artifacts_valid`)
# ---------------------------------------------------------------------------

def test_model_artifacts_valid_still_reverifies_mid_run() -> None:
    registry = _RecordingRegistry()
    executor = _executor(model_registry=registry)
    assert executor._model_artifacts_valid() is True

    registry.fail = True  # e.g. artifacts deleted/replaced while running
    assert executor._model_artifacts_valid() is False
    assert len(registry.calls) >= 3  # construction + two mid-run checks


def test_model_artifacts_valid_is_false_once_the_registry_is_cleared() -> None:
    # Reviewer gap: clearing the registry mid-run used to report "valid".
    executor = _executor(model_registry=_RecordingRegistry())

    executor.model_registry = None
    executor.strategist = _StrategistDouble(model_registry=None)

    assert executor._model_artifacts_valid() is False


def test_model_artifacts_valid_is_false_when_the_registry_cannot_verify() -> None:
    executor = _executor(model_registry=_RecordingRegistry())

    executor.model_registry = _RegistryWithoutVerify()

    assert executor._model_artifacts_valid() is False


def test_model_artifacts_valid_falls_back_to_the_strategist_registry() -> None:
    # The live path never injects a registry: after `model_registry` is cleared
    # on the executor, the strategist's verified registry still answers.
    strategist_registry = _RecordingRegistry()
    executor = _executor(
        strategist=_StrategistDouble(model_registry=strategist_registry),
        model_registry=_RecordingRegistry(),
    )

    executor.model_registry = None

    assert executor._model_artifacts_valid() is True
    assert strategist_registry.calls[-1] == REQUIRED_LIVE_MODEL_ROLES


def test_mid_run_verification_checks_the_same_role_contract() -> None:
    registry = _RecordingRegistry()
    executor = _executor(model_registry=registry)
    executor._model_artifacts_valid()

    assert registry.calls[-1] == REQUIRED_LIVE_MODEL_ROLES
