"""
SPEC-W1-07 / FBOT-01 (D3): the live startup contract must be proven BEFORE any
broker (capital) exists.

The tests drive the REAL ``PointInTimeFeatureStore`` and the REAL
``ModelRegistry`` with hermetic, in-memory/tmp-path artifacts -- no Alpaca, no
network, no XGBoost training. ``run_bot.run_dual`` is exercised end-to-end with
``src.broker.Broker`` replaced by a stub that fails loudly if it is constructed
before the contract passes (invariant I1).

Coverage semantics under test (SPEC-W1-07 invariants):

* ``I1``  no ``Broker()`` before ``verify_live_startup_contract`` succeeds.
* ``I2``  a missing ``expected_return`` artifact aborts with ``SystemExit(1)``
          and a message naming ``python train_dual.py``.
* ``I3``  only records with ``available_at <= as_of`` and
          ``age <= max_staleness_seconds`` count as fresh prices.
* ``I4``  < ``min_price_coverage`` symbols with a fresh price => abort.
* ``I5``  < ``min_feature_coverage`` symbols with a complete interday feature
          row => abort.
* ``I6``  ``regime`` is declared deterministic -- never a required artifact.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

import config
import run_bot
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.model_io import ModelRegistry
from src.startup_contract import (
    DETERMINISTIC_ROLE_CONTRACT,
    REQUIRED_LIVE_MODEL_ROLES,
    StartupContractError,
    verify_live_startup_contract,
)

# Fixed decision timestamp: deterministic freshness arithmetic, and far enough
# from "now" that no test can accidentally depend on the wall clock.
AS_OF = datetime(2026, 6, 1, 15, 30, tzinfo=timezone.utc)

# Enough daily closes for every price-derived interday feature (ret_252 needs
# > 252 observations) so a healthy store is genuinely feature-complete.
HISTORY_DAYS = 300

# Kept as a distinct name: monkeypatching `src.model_io.ModelRegistry` must not
# make this module's own factory recurse into the patch.
_RealModelRegistry = ModelRegistry


class _StubExpectedReturnModel:
    """Minimal predict-capable double; registry.verify only needs metadata."""

    def predict(self, features):  # noqa: ANN001, ANN201 - test double
        return np.zeros(len(features), dtype="float64")


class _BrokerConstructed(RuntimeError):
    """Sentinel: proves run_dual reached broker construction (contract passed)."""


def _forbidden_broker():
    """Broker stub that fails the test if capital is ever reachable early."""
    raise AssertionError(
        "Broker must NOT be constructed before verify_live_startup_contract passes"
    )


# ---------------------------------------------------------------------------
# Hermetic fixtures/builders
# ---------------------------------------------------------------------------


def _populate_prices(
    store: PointInTimeFeatureStore,
    symbols: list[str],
    *,
    as_of: datetime = AS_OF,
    days: int = HISTORY_DAYS,
    availability_lag: timedelta = timedelta(0),
) -> int:
    """Insert `days` daily OHLCV records per symbol ending at `as_of`.

    ``availability_lag`` shifts every ``available_at`` forward, which is how the
    staleness / not-yet-knowable tests age the book without touching values.
    """
    records: list[PointInTimeRecord] = []
    for offset, symbol in enumerate(symbols):
        for day in range(days):
            event_time = as_of - timedelta(days=days - 1 - day)
            available_at = event_time + availability_lag
            close = 100.0 + offset * 10.0 + day * 0.1
            values = {
                "close": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "volume": 1000.0 + day,
            }
            for field, value in values.items():
                records.append(
                    PointInTimeRecord(
                        event_time=event_time,
                        available_at=available_at,
                        source="test",
                        entity_id=symbol,
                        field=field,
                        value=value,
                    )
                )
    return store.upsert_records(records)


def _make_store(
    *,
    symbols: list[str],
    days: int = HISTORY_DAYS,
    availability_lag: timedelta = timedelta(0),
    as_of: datetime = AS_OF,
    storage_path: str | None = None,
) -> PointInTimeFeatureStore:
    """Build a populated, persisted PIT store at an isolated path.

    ``run_bot.run_dual`` hydrates from ``config.FEATURE_STORE_PATH`` (conftest
    points it at a per-test tmp dir), so persisting keeps the direct
    ``verify_live_startup_contract`` tests and the end-to-end ``run_dual`` tests
    exercising the same data.
    """
    store = PointInTimeFeatureStore(storage_path or config.FEATURE_STORE_PATH)
    if symbols:
        _populate_prices(
            store,
            symbols,
            as_of=as_of,
            days=days,
            availability_lag=availability_lag,
        )
    store.save_to_disk()
    return store


def _registry_with_expected_return(registry_dir: Path) -> ModelRegistry:
    """A registry whose only role is the required ``expected_return`` regressor."""
    registry = _RealModelRegistry(str(registry_dir))
    registry.register(
        "expected_return",
        _StubExpectedReturnModel(),
        feature_columns=("ret_63", "vol_63"),
    )
    return registry


def _use_live_universe(monkeypatch, symbols: list[str]) -> None:
    """Pin the dual engine's universe so run_dual verifies only our fixtures."""
    monkeypatch.setattr(config, "CORE_UNIVERSE", tuple(symbols))
    monkeypatch.setattr(config, "HEDGE_UNIVERSE", ())


# ---------------------------------------------------------------------------
# Required tests
# ---------------------------------------------------------------------------


def test_missing_expected_return_aborts_before_broker(monkeypatch, tmp_path, capsys):
    """I1/I2: no artifact => SystemExit(1) with an actionable message, no Broker."""
    _make_store(symbols=["AAA", "BBB"])
    _use_live_universe(monkeypatch, ["AAA", "BBB"])

    empty_registry_dir = tmp_path / "empty_registry"
    monkeypatch.setattr(
        "src.model_io.ModelRegistry",
        lambda registry_dir=None: _RealModelRegistry(str(empty_registry_dir)),
    )
    monkeypatch.setattr("src.broker.Broker", _forbidden_broker)

    with pytest.raises(SystemExit) as exc_info:
        run_bot.run_dual()

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "[startup] ABORT" in out
    # The message must name the command that fixes it.
    assert "python train_dual.py" in out
    assert "expected_return" in out
    # ... and the data remedy too, so the operator has the full sequence.
    assert "python build_feature_store.py" in out


def test_low_price_coverage_aborts(tmp_path):
    """I4: 50% fresh prices vs the 90% floor => abort listing the blind symbols."""
    symbols = ["AAA", "BBB", "CCC", "DDD"]
    store = _make_store(symbols=symbols[:2])  # only half the universe has data
    registry = _registry_with_expected_return(tmp_path / "registry")

    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=symbols,
            as_of=AS_OF,
        )

    error = exc_info.value
    assert error.coverage.price_coverage == pytest.approx(0.5)
    assert error.coverage.symbols_with_price == ("AAA", "BBB")
    assert error.coverage.missing_symbols == ("CCC", "DDD")
    message = str(error)
    assert "CCC" in message and "DDD" in message
    assert "50%" in message
    assert "python build_feature_store.py" in message
    assert "python train_dual.py" in message


def test_stale_prices_do_not_count(tmp_path):
    """I3: a price older than the freshness window contributes ZERO coverage."""
    symbols = ["AAA", "BBB"]
    stale_seconds = int(config.STARTUP_MAX_DATA_STALENESS_SECONDS) * 2
    store = _make_store(
        symbols=symbols,
        availability_lag=timedelta(seconds=stale_seconds),
    )
    registry = _registry_with_expected_return(tmp_path / "registry")

    # Thresholds relaxed: the reported numbers themselves must be zero, proving
    # the stale book is measured, not merely rejected by the threshold.
    report = verify_live_startup_contract(
        feature_store=store,
        model_registry=registry,
        symbols=symbols,
        as_of=AS_OF,
        min_price_coverage=0.0,
        min_feature_coverage=0.0,
    )
    assert report.coverage.price_coverage == 0.0
    assert report.coverage.symbols_with_price == ()
    assert report.coverage.missing_symbols == ("AAA", "BBB")
    assert report.coverage.stalest_seconds >= stale_seconds

    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=symbols,
            as_of=AS_OF,
        )
    assert "Price coverage 0%" in str(exc_info.value)


def test_low_feature_coverage_aborts(tmp_path):
    """I5: fresh prices but an incomplete feature row => abort."""
    symbols = ["AAA", "BBB"]
    # 40 daily closes: ret_63/ret_126/ret_252 are unavailable => row incomplete.
    store = _make_store(symbols=symbols, days=40)
    registry = _registry_with_expected_return(tmp_path / "registry")

    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=symbols,
            as_of=AS_OF,
        )

    coverage = exc_info.value.coverage
    assert coverage.price_coverage == 1.0  # prices are fine ...
    assert coverage.feature_coverage == 0.0  # ... the model inputs are not
    message = str(exc_info.value)
    assert "Feature coverage 0%" in message
    assert "AAA" in message and "BBB" in message


def test_happy_path_returns_report(tmp_path):
    """Registry + full fresh coverage => a report (and nothing raised)."""
    symbols = ["BTC/USD", "ETH/USD", "AAPL"]
    store = _make_store(symbols=symbols)
    registry = _registry_with_expected_return(tmp_path / "registry")

    report = verify_live_startup_contract(
        feature_store=store,
        model_registry=registry,
        symbols=symbols,
        as_of=AS_OF,
    )

    assert report.problems == ()
    assert report.registry_roles == ("expected_return",)
    coverage = report.coverage
    assert coverage.symbols_required == tuple(symbols)
    assert coverage.symbols_with_price == tuple(symbols)
    assert coverage.price_coverage == 1.0
    assert coverage.feature_coverage == 1.0
    assert coverage.missing_symbols == ()
    assert coverage.as_of == AS_OF
    assert coverage.as_of.tzinfo is timezone.utc
    assert 0.0 <= coverage.stalest_seconds <= config.STARTUP_MAX_DATA_STALENESS_SECONDS


# ---------------------------------------------------------------------------
# Negative / adversarial
# ---------------------------------------------------------------------------


def test_corrupt_expected_return_artifact_aborts_before_broker(
    monkeypatch, tmp_path, capsys
):
    """A registered-but-corrupt artifact must abort before Broker(), not at predict time."""
    registry_dir = tmp_path / "registry"
    registry_dir.mkdir()
    artifact_path = registry_dir / "expected_return.json"
    # Declares a valid objective (so the contract check passes) but is not a
    # loadable booster -> ModelRegistry.verify must raise ModelArtifactError.
    artifact_path.write_text(
        json.dumps({"learner": {"objective": {"name": "reg:squarederror"}}}),
        encoding="utf-8",
    )
    (registry_dir / "registry.json").write_text(
        json.dumps(
            {
                "expected_return": {
                    "model_path": str(artifact_path),
                    "feature_columns": ["ret_63", "vol_63"],
                    "horizon": "interday",
                    "estimator_type": "regressor",
                    "objective": "reg:squarederror",
                    "trained_at": "2026-05-01T00:00:00Z",
                }
            }
        ),
        encoding="utf-8",
    )

    store = _make_store(symbols=["AAA", "BBB"])
    registry = _RealModelRegistry(str(registry_dir))

    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=["AAA", "BBB"],
            as_of=AS_OF,
        )
    error = exc_info.value
    assert error.coverage.price_coverage == 1.0  # data is fine; the model is not
    assert "expected_return" in str(error)
    assert "python train_dual.py" in str(error)

    # End to end: abort happens while Broker() is still unreachable.
    _use_live_universe(monkeypatch, ["AAA", "BBB"])
    monkeypatch.setattr(config, "MODEL_REGISTRY_DIR", str(registry_dir))
    monkeypatch.setattr("src.broker.Broker", _forbidden_broker)

    with pytest.raises(SystemExit) as exit_info:
        run_bot.run_dual()

    assert exit_info.value.code == 1
    out = capsys.readouterr().out
    assert "[startup] ABORT" in out
    assert "python train_dual.py" in out


def test_macro_only_store_has_zero_price_coverage(tmp_path):
    """Macro records only (no prices) => price coverage 0 => abort."""
    store = PointInTimeFeatureStore(config.FEATURE_STORE_PATH)
    store.upsert_records(
        [
            PointInTimeRecord(
                event_time=AS_OF - timedelta(days=day),
                available_at=AS_OF - timedelta(days=day),
                source="fred",
                entity_id="US10Y",
                field="yield",
                value=4.2,
            )
            for day in range(30)
        ]
    )
    store.save_to_disk()
    registry = _registry_with_expected_return(tmp_path / "registry")

    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=["AAA", "BBB"],
            as_of=AS_OF,
        )

    coverage = exc_info.value.coverage
    assert coverage.price_coverage == 0.0
    assert coverage.symbols_with_price == ()
    assert "Price coverage 0%" in str(exc_info.value)


def test_naive_as_of_is_treated_as_utc(tmp_path):
    """A naive as_of means UTC (documented) -- never the host's local offset."""
    symbols = ["AAA", "BBB"]
    store = _make_store(symbols=symbols)
    registry = _registry_with_expected_return(tmp_path / "registry")

    aware = verify_live_startup_contract(
        feature_store=store,
        model_registry=registry,
        symbols=symbols,
        as_of=AS_OF,
    )
    naive = verify_live_startup_contract(
        feature_store=store,
        model_registry=registry,
        symbols=symbols,
        as_of=AS_OF.replace(tzinfo=None),
    )

    assert naive.coverage.as_of == AS_OF
    assert naive.coverage.as_of.tzinfo is timezone.utc
    assert naive.coverage.price_coverage == aware.coverage.price_coverage == 1.0
    assert naive.coverage.stalest_seconds == aware.coverage.stalest_seconds
    assert naive.coverage.feature_coverage == aware.coverage.feature_coverage


def test_registry_read_only_fs_aborts_before_broker(monkeypatch, capsys):
    """Provider/FS outage at startup => abort, never a retry loop racing Broker()."""
    _make_store(symbols=["AAA", "BBB"])
    _use_live_universe(monkeypatch, ["AAA", "BBB"])

    def _read_only_registry(registry_dir=None):
        raise OSError("[Errno 30] Read-only file system: registry.json")

    monkeypatch.setattr("src.model_io.ModelRegistry", _read_only_registry)
    monkeypatch.setattr("src.broker.Broker", _forbidden_broker)

    with pytest.raises(SystemExit) as exc_info:
        run_bot.run_dual()

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "[startup] ABORT" in out
    assert "python train_dual.py" in out


def test_run_dual_constructs_broker_only_after_contract_passes(monkeypatch, tmp_path):
    """I1 (positive half): a satisfied contract DOES reach Broker(), and only then."""
    # run_dual stamps as_of = datetime.now(UTC), so a happy-path store must end
    # at the wall clock for its prices to be genuinely fresh.
    now_utc = datetime.now(timezone.utc)
    _make_store(symbols=["AAA", "BBB"], as_of=now_utc)
    _use_live_universe(monkeypatch, ["AAA", "BBB"])
    # SPEC-W7-06l: live startup now requires fresh live news in news.jsonl
    # (native NewsEvent schema matching PointInTimeFeatureStore.load_from_disk).
    fs_dir = Path(config.FEATURE_STORE_PATH)
    fs_dir.mkdir(parents=True, exist_ok=True)
    (fs_dir / "news.jsonl").write_text(
        json.dumps(
            {
                "event_id": "live-1",
                "event_time": now_utc.isoformat(),
                "available_at": now_utc.isoformat(),
                "source": "gdelt",
                "text_hash": "a" * 64,
                "tickers": ["AAA"],
                "themes": ["gdelt"],
                "embedding": [],
                "source_weight": 1.0,
                "event_weight": 1.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "src.model_io.ModelRegistry",
        lambda registry_dir=None: _registry_with_expected_return(
            tmp_path / "registry"
        ),
    )

    constructed: list[bool] = []

    def _broker():
        constructed.append(True)
        raise _BrokerConstructed("broker reached after contract success")

    monkeypatch.setattr("src.broker.Broker", _broker)

    with pytest.raises(_BrokerConstructed):
        run_bot.run_dual()

    assert constructed == [True]


def test_empty_universe_aborts(tmp_path):
    """An empty universe can never satisfy a coverage contract."""
    store = _make_store(symbols=["AAA"])
    registry = _registry_with_expected_return(tmp_path / "registry")

    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=[],
            as_of=AS_OF,
        )
    assert "No live symbols" in str(exc_info.value)


def test_regime_role_is_declared_deterministic(tmp_path):
    """I6: regime is deterministic -- the contract states it and never requires it."""
    assert REQUIRED_LIVE_MODEL_ROLES == ("expected_return",)
    assert "regime" in DETERMINISTIC_ROLE_CONTRACT
    assert "_classify_regime" in DETERMINISTIC_ROLE_CONTRACT["regime"]

    store = _make_store(symbols=["AAA"])
    registry = _registry_with_expected_return(tmp_path / "registry")

    # Explicitly *requiring* the deterministic role is a contract violation, so
    # it can never be silently demanded (which would block every live start).
    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=["AAA"],
            as_of=AS_OF,
            required_roles=("expected_return", "regime"),
        )
    message = str(exc_info.value)
    assert "deterministic" in message
    assert "regime" in message


def test_closed_market_equity_close_allowed_off_hours_but_strict_during_session_and_for_crypto(
    tmp_path,
):
    """SPEC-W6-06: off-hours equity closes relax, session/crypto stay strict."""
    from src.startup_contract import (
        CLOSED_MARKET_EQUITY_MAX_STALENESS_SECONDS,
        _is_crypto_symbol,
        _is_us_equity_regular_hours,
    )

    assert CLOSED_MARKET_EQUITY_MAX_STALENESS_SECONDS == 4 * 24 * 3600
    # Sunday 2026-12-06 12:00 UTC == 07:00 ET Sunday (off-hours).
    sunday = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    # Monday 2026-12-07 16:30 UTC == 11:30 ET (XNYS regular session).
    monday_session = datetime(2026, 12, 7, 16, 30, tzinfo=timezone.utc)
    assert _is_us_equity_regular_hours(sunday) is False
    assert _is_us_equity_regular_hours(monday_session) is True
    assert _is_crypto_symbol("BTC/USD") is True
    assert _is_crypto_symbol("AAPL") is False

    registry = _registry_with_expected_return(tmp_path / "registry")
    symbols = ["AAPL", "BTC/USD"]

    def _build(name: str, equity_end, crypto_end):
        store = PointInTimeFeatureStore(str(tmp_path / name))
        _populate_prices(store, ["AAPL"], as_of=equity_end)
        _populate_prices(store, ["BTC/USD"], as_of=crypto_end)
        store.save_to_disk()
        return store

    # 1. Sunday 1.6d-old equity + fresh crypto passes iff allow=True.
    store = _build(
        "sunday_1_6d",
        sunday - timedelta(days=1.6),
        sunday - timedelta(seconds=120),
    )
    report = verify_live_startup_contract(
        feature_store=store,
        model_registry=registry,
        symbols=symbols,
        as_of=sunday,
        allow_closed_market_equity_close=True,
    )
    assert report.coverage.price_coverage == pytest.approx(1.0)
    assert set(report.coverage.symbols_with_price) == set(symbols)
    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=store,
            model_registry=registry,
            symbols=symbols,
            as_of=sunday,
            allow_closed_market_equity_close=False,
        )
    assert exc_info.value.coverage.price_coverage == pytest.approx(0.5)
    assert exc_info.value.coverage.missing_symbols == ("AAPL",)

    # 2. Sunday >4d-old equity STILL fails even with allow=True.
    stale_store = _build(
        "sunday_stale",
        sunday - timedelta(days=5),
        sunday - timedelta(seconds=120),
    )
    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=stale_store,
            model_registry=registry,
            symbols=symbols,
            as_of=sunday,
            allow_closed_market_equity_close=True,
        )
    assert exc_info.value.coverage.price_coverage == pytest.approx(0.5)
    assert exc_info.value.coverage.missing_symbols == ("AAPL",)

    # 3. Sunday stale crypto (>900s) STILL fails even with allow=True.
    crypto_stale_store = _build(
        "sunday_crypto_stale",
        sunday - timedelta(days=1.6),
        sunday - timedelta(seconds=2000),
    )
    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=crypto_stale_store,
            model_registry=registry,
            symbols=symbols,
            as_of=sunday,
            allow_closed_market_equity_close=True,
        )
    assert exc_info.value.coverage.price_coverage == pytest.approx(0.5)
    assert exc_info.value.coverage.missing_symbols == ("BTC/USD",)

    # 4. Monday 11:30 AM ET session: 1.6d-old equity STILL fails even with allow.
    monday_store = _build(
        "monday_session",
        monday_session - timedelta(days=1.6),
        monday_session - timedelta(seconds=120),
    )
    with pytest.raises(StartupContractError) as exc_info:
        verify_live_startup_contract(
            feature_store=monday_store,
            model_registry=registry,
            symbols=symbols,
            as_of=monday_session,
            allow_closed_market_equity_close=True,
        )
    assert exc_info.value.coverage.price_coverage == pytest.approx(0.5)
    assert exc_info.value.coverage.missing_symbols == ("AAPL",)


def test_hourly_bar_grace_accepts_completed_hour_and_rejects_stale_or_negative(
    tmp_path: Path,
) -> None:
    """SPEC-W6-07: hourly_bar_grace_seconds=3600 accepts a 1,750s-old completed
    hourly bar while rejecting > 4,500s stale bars and invalid negative/bool grace.
    """
    registry = _registry_with_expected_return(tmp_path / "registry")
    as_of = datetime(2026, 12, 6, 11, 29, tzinfo=timezone.utc)
    symbols = ["BTC/USD"]

    def _build(name: str, age_seconds: float) -> PointInTimeFeatureStore:
        store = PointInTimeFeatureStore(str(tmp_path / name))
        _populate_prices(
            store,
            symbols,
            as_of=as_of - timedelta(seconds=age_seconds),
            days=HISTORY_DAYS,
        )
        return store

    # 1,750s old (completed 11:00Z bar at 11:29Z): fails default grace=0, passes grace=3600
    hour_store = _build("completed_hour", 1750.0)
    with pytest.raises(StartupContractError):
        verify_live_startup_contract(
            feature_store=hour_store,
            model_registry=registry,
            symbols=symbols,
            as_of=as_of,
            max_staleness_seconds=900,
        )
    ok = verify_live_startup_contract(
        feature_store=hour_store,
        model_registry=registry,
        symbols=symbols,
        as_of=as_of,
        max_staleness_seconds=900,
        hourly_bar_grace_seconds=3600,
    )
    assert ok.coverage.price_coverage == pytest.approx(1.0)

    # 5,000s old (> 900 + 3600 = 4500s): still fails closed
    stale_store = _build("missed_hour", 5000.0)
    with pytest.raises(StartupContractError):
        verify_live_startup_contract(
            feature_store=stale_store,
            model_registry=registry,
            symbols=symbols,
            as_of=as_of,
            max_staleness_seconds=900,
            hourly_bar_grace_seconds=3600,
        )

    # Negative or bool grace rejected
    with pytest.raises(ValueError, match="hourly_bar_grace_seconds"):
        verify_live_startup_contract(
            feature_store=hour_store,
            model_registry=registry,
            symbols=symbols,
            as_of=as_of,
            hourly_bar_grace_seconds=-1,
        )
    with pytest.raises(ValueError, match="hourly_bar_grace_seconds"):
        verify_live_startup_contract(
            feature_store=hour_store,
            model_registry=registry,
            symbols=symbols,
            as_of=as_of,
            hourly_bar_grace_seconds=True,  # type: ignore[arg-type]
        )
