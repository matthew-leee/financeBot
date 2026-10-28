"""SPEC-W2-03 / FBOT-03(c): macro rate-guard on duration/credit ETFs.

All fixtures are in-memory PIT records -- no network, no wall clock. The tests
pin the contract that matters for capital:

  * only defined regimes block (an inverted curve alone does not),
  * thresholds are inclusive,
  * stale/missing macro data blocks ALL guarded symbols (fail closed),
  * revisions published after ``as_of`` are invisible,
  * OAS percent -> bps conversion happens exactly once,
  * blocked rows carry a persisted ``guard_reason`` across JSON round-trips,
  * the executor refuses an entry from a guarded/stale allocation,
  * same-day vintages collapse deterministically regardless of record order,
  * the gate is monotone in risk (I3) and its thresholds are recordable (I5).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src.data import FeatureSnapshot, PointInTimeFeatureStore, PointInTimeRecord
from src.fifo import FIFOInventory
from src.guardrails import RiskLimits, RiskState, RiskStateMachine
from src.portfolio_manager import PortfolioManager
from src.rate_guard import (
    RateGuardState,
    RateRegime,
    apply_rate_guard,
    evaluate_rate_guard,
    rate_guard_thresholds_dict,
)
from src.strategist import (
    AllocationMatrix,
    InterdayStrategist,
    StrategistConfig,
    TargetAllocation,
)
from src.tactical_executor import TacticalExecutor
from tests.conftest import MockBroker

UTC = timezone.utc
AS_OF = datetime(2026, 1, 30, 21, 0, tzinfo=UTC)
LATEST_EVENT = datetime(2026, 1, 30, 13, 0, tzinfo=UTC)

_GUARDED = ("TLT", "IEF", "LQD", "HYG")
_FIELDS = {
    "DGS10": "yield",
    "DGS2": "yield",
    "DFII10": "real_yield",
    "BAMLH0A0HYM2": "spread_pct",
}


# ---------------------------------------------------------------------------
# PIT record / store builders
# ---------------------------------------------------------------------------


def _values(last: float, prior: float, n: int = 25) -> list[float]:
    """A flat history ending at ``last`` whose 20-observation change is known."""
    values = [float(prior)] * n
    values[-1] = float(last)
    return values


def _ident(series_id: str, naming: str) -> tuple[str, str]:
    """Record identity in either supported naming convention."""
    if naming == "series_id":
        return series_id, _FIELDS[series_id]
    if naming == "config":
        entity_id, field, _lag = config.FRED_SERIES[series_id]
        return entity_id, field
    raise AssertionError(f"unknown naming convention {naming!r}")


def _series_records(
    series_id: str,
    values: list[float],
    *,
    end: datetime = LATEST_EVENT,
    naming: str = "series_id",
    available_lag: timedelta = timedelta(hours=1),
) -> list[PointInTimeRecord]:
    entity_id, field = _ident(series_id, naming)
    records: list[PointInTimeRecord] = []
    for offset, value in enumerate(values):
        event_time = end - timedelta(days=(len(values) - 1 - offset))
        records.append(
            PointInTimeRecord(
                event_time=event_time,
                available_at=event_time + available_lag,
                source="fred",
                entity_id=entity_id,
                field=field,
                value=float(value),
                revision_id=f"{series_id}:{event_time.date().isoformat()}:{value}",
            )
        )
    return records


def _build_records(
    *,
    dgs10: float = 4.10,
    dgs2: float = 3.90,
    dfii10: tuple[float, float] = (1.50, 1.50),
    hy_oas: tuple[float, float] = (3.50, 3.50),
    end: datetime = LATEST_EVENT,
    naming: str = "series_id",
    include_dfii10: bool = True,
    include_hy_oas: bool = True,
    n: int = 25,
    available_lag: timedelta = timedelta(hours=1),
    extra_records: tuple[PointInTimeRecord, ...] = (),
) -> list[PointInTimeRecord]:
    records = _series_records(
        "DGS10",
        [dgs10],
        end=end,
        naming=naming,
        available_lag=available_lag,
    )
    records += _series_records(
        "DGS2", [dgs2], end=end, naming=naming, available_lag=available_lag
    )
    if include_dfii10:
        records += _series_records(
            "DFII10",
            _values(*dfii10, n=n),
            end=end,
            naming=naming,
            available_lag=available_lag,
        )
    if include_hy_oas:
        records += _series_records(
            "BAMLH0A0HYM2",
            _values(*hy_oas, n=n),
            end=end,
            naming=naming,
            available_lag=available_lag,
        )
    records.extend(extra_records)
    return records


def _store(records: list[PointInTimeRecord]) -> PointInTimeFeatureStore:
    store = PointInTimeFeatureStore()
    store.upsert_records(records)
    return store


def _built_store(**kwargs) -> PointInTimeFeatureStore:
    return _store(_build_records(**kwargs))


# ---------------------------------------------------------------------------
# Allocation helpers
# ---------------------------------------------------------------------------


def _target(symbol: str, weight: float = 0.10, **overrides) -> TargetAllocation:
    base = dict(
        symbol=symbol,
        target_weight=weight,
        min_weight=weight * 0.5,
        max_weight=weight * 1.5,
        direction_bias="long" if weight > 0 else "flat",
        volatility_ceiling=0.12,
        rebalance_priority=abs(weight),
        horizon_days=5,
        as_of=AS_OF,
        expected_return=0.02,
        expected_volatility=0.10,
    )
    base.update(overrides)
    return TargetAllocation(**base)


def _rows() -> dict[str, TargetAllocation]:
    return {
        symbol: _target(symbol)
        for symbol in ("TLT", "IEF", "LQD", "HYG", "AAA")
    }


def _assert_blocked(row: TargetAllocation, reason: str) -> None:
    assert row.target_weight == 0.0
    assert row.min_weight == 0.0
    assert row.max_weight == 0.0
    assert row.direction_bias == "flat"
    assert row.expected_return is None
    assert row.guard_reason == reason


def _assert_untouched(row: TargetAllocation) -> None:
    assert row.target_weight == pytest.approx(0.10)
    assert row.min_weight == pytest.approx(0.05)
    assert row.max_weight == pytest.approx(0.15)
    assert row.direction_bias == "long"
    assert row.expected_return == pytest.approx(0.02)
    assert row.guard_reason is None


# ---------------------------------------------------------------------------
# Required tests (exact names from SPEC-W2-03)
# ---------------------------------------------------------------------------


def test_rising_real_yield_blocks_duration() -> None:
    # +30 bps real-yield rise, curve +20 bps (below bear-steepener's +25).
    store = _built_store(dfii10=(1.80, 1.50), dgs10=4.20, dgs2=4.00)
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.stale is False
    assert state.regime is RateRegime.RISING_REAL_YIELD
    assert state.dfii10 == pytest.approx(1.80)
    assert state.real_yield_change_20d_bps == pytest.approx(30.0)

    rows = _rows()
    applied = apply_rate_guard(rows, state)
    assert applied is rows  # dict rows are updated in place

    for symbol in ("TLT", "IEF", "LQD"):
        _assert_blocked(rows[symbol], "rate_guard:rising_real_yield")
    # HYG is only blocked by credit stress; a real-yield shock is not a
    # high-yield default event.
    _assert_untouched(rows["HYG"])
    _assert_untouched(rows["AAA"])


def test_credit_stress_blocks_credit_and_duration() -> None:
    # HY OAS +60 bps (4.10% vs 3.50%), i.e. 410 bps level -> change trigger.
    store = _built_store(hy_oas=(4.10, 3.50), dfii10=(1.50, 1.50))
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.stale is False
    assert state.regime is RateRegime.CREDIT_STRESS
    assert state.hy_oas_bps == pytest.approx(410.0)
    assert state.hy_oas_change_20d_bps == pytest.approx(60.0)

    rows = _rows()
    apply_rate_guard(rows, state)
    for symbol in _GUARDED:
        _assert_blocked(rows[symbol], "rate_guard:credit_stress")
    _assert_untouched(rows["AAA"])


def test_neutral_allows_duration() -> None:
    # +20 bps curve, unchanged real yield, unchanged OAS -> neutral.
    store = _built_store(dgs10=4.10, dgs2=3.90)
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.stale is False
    assert state.regime is RateRegime.NEUTRAL
    assert state.blocked_symbols == ()
    assert state.slope_2s10s_bps == pytest.approx(20.0)

    rows = _rows()
    apply_rate_guard(rows, state)
    for symbol, row in rows.items():
        _assert_untouched(row)


def test_stale_macro_blocks_all() -> None:
    # Every series' latest observation/availability is 5 days old: well beyond
    # the 72h freshness budget, so the guard must fail closed for all symbols.
    stale_end = LATEST_EVENT - timedelta(days=5)
    store = _built_store(end=stale_end)
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.stale is True
    assert any(reason.startswith("stale_series:") for reason in state.reasons)
    assert set(state.blocked_symbols) == set(_GUARDED)

    rows = _rows()
    apply_rate_guard(rows, state)
    for symbol in _GUARDED:
        _assert_blocked(rows[symbol], "rate_guard:stale")
    _assert_untouched(rows["AAA"])


def test_pit_no_lookahead() -> None:
    # The baseline real-yield series is flat (NEUTRAL). A revision that would
    # classify RISING_REAL_YIELD is published AFTER as_of and must be invisible.
    future_revision = PointInTimeRecord(
        event_time=LATEST_EVENT,
        available_at=AS_OF + timedelta(days=1),
        source="fred",
        entity_id="DFII10",
        field="real_yield",
        value=2.00,
        revision_id="DFII10:future-revision",
    )
    store = _built_store(
        dfii10=(1.50, 1.50),
        extra_records=(future_revision,),
    )

    state = evaluate_rate_guard(store, as_of=AS_OF)
    assert state.dfii10 == pytest.approx(1.50)
    assert state.real_yield_change_20d_bps == pytest.approx(0.0)
    assert state.regime is RateRegime.NEUTRAL
    assert state.stale is False

    # Once the revision is knowable the same store must expose it: this proves
    # the filter is PIT, not a permanently ignored record.
    later = AS_OF + timedelta(days=1, hours=1)
    later_state = evaluate_rate_guard(store, as_of=later)
    assert later_state.dfii10 == pytest.approx(2.00)
    assert later_state.real_yield_change_20d_bps == pytest.approx(50.0)
    assert later_state.regime is RateRegime.RISING_REAL_YIELD


class _TelemetryBroker(MockBroker):
    """Broker double exposing the risk telemetry the executor expects."""

    def __init__(self) -> None:
        super().__init__()
        self.open_order_count = 0
        self.api_error_rate = 0.0


class _EntryStore:
    """Minimal store double: a TLT price plus optional PIT records."""

    def __init__(self, records: list[PointInTimeRecord] | None = None) -> None:
        self._by_key = {
            (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id): rec
            for rec in (records or [])
        }

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        frame = pd.DataFrame.from_dict(
            {
                symbol: {
                    "last_price": 100.0,
                    "price_age_seconds": 0.0,
                    # A REAL 5 bps book around 100.0 plus its own age: the
                    # entry hurdle accepts nothing less (SPEC-W2-04 I3).
                    "bid": 100.0 * (1.0 - 5.0 / 2.0 / 10_000.0),
                    "ask": 100.0 * (1.0 + 5.0 / 2.0 / 10_000.0),
                    "quote_age_seconds": 0.0,
                    "spread_bps": 5.0,
                    "vwap_distance": 0.0,
                    "order_flow_imbalance": 0.0,
                    "volume_percentile": 0.5,
                }
                for symbol in symbols
            },
            orient="index",
        )
        return FeatureSnapshot(
            frame=frame, as_of=as_of, horizon="intraday", lineage={}
        )


class _Registry:
    def verify(self, required_roles) -> None:
        return None


class _Strategist:
    def __init__(self, matrix: AllocationMatrix) -> None:
        self._matrix = matrix
        self.model_registry = _Registry()

    def generate_allocation(self, *, as_of):
        return self._matrix


def _matrix(rows: dict[str, TargetAllocation]) -> AllocationMatrix:
    return AllocationMatrix(
        as_of=AS_OF,
        rows=rows,
        covariance_version="cov-test",
        feature_snapshot_id="snapshot-test",
        regime="risk_on",
    )


def _executor(tmp_path, matrix: AllocationMatrix, store: _EntryStore):
    broker = _TelemetryBroker()
    portfolio_manager = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "portfolio_state.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    executor = TacticalExecutor(
        strategist=_Strategist(matrix),
        portfolio_manager=portfolio_manager,
        feature_store=store,
        risk_machine=risk,
        broker=broker,
        equity_curve_path=str(tmp_path / "equity_curve.jsonl"),
    )
    return executor, broker, risk


def test_executor_refuses_entry_on_stale_allocation_guard(
    tmp_path, capsys
) -> None:
    guarded = _matrix(
        {
            "TLT": _target(
                "TLT", guard_reason="rate_guard:stale", expected_return=0.05
            )
        }
    )
    executor, broker, risk = _executor(tmp_path, guarded, _EntryStore())
    decision = risk.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="TLT", allocation=guarded, risk_decision=decision, now=AS_OF
    )

    assert intent is None
    assert broker.submitted == []
    output = capsys.readouterr().out
    assert "[executor] skip entry TLT: rate_guard:stale" in output

    # A stale matrix may also be UNBLOCKED on disk (written before the macro
    # shock). The executor's entry-time PIT re-check must still refuse: an empty
    # macro store is stale, never neutral.
    unguarded = _matrix({"TLT": _target("TLT", expected_return=0.05)})
    intent = executor.process_symbol(
        symbol="TLT", allocation=unguarded, risk_decision=decision, now=AS_OF
    )
    assert intent is None
    assert broker.submitted == []
    output = capsys.readouterr().out
    assert "[executor] skip entry TLT: rate_guard:stale" in output


def test_executor_rate_guard_disabled_skips_recheck(tmp_path, monkeypatch) -> None:
    matrix = _matrix({"TLT": _target("TLT")})
    executor, _, _ = _executor(tmp_path, matrix, _EntryStore())
    monkeypatch.setattr(config, "RATE_GUARD_ENABLED", False)

    # With the gate disabled (explicit research/ablation mode) the entry-time
    # PIT re-check must not block even with an empty macro store.
    assert (
        executor._rate_guard_entry_block_reason(symbol="TLT", now=AS_OF) is None
    )


def test_threshold_boundary_is_inclusive() -> None:
    # Exactly +25 bps real-yield change -> RISING_REAL_YIELD.
    rising = evaluate_rate_guard(
        _built_store(dfii10=(1.75, 1.50), dgs10=4.20, dgs2=4.00), as_of=AS_OF
    )
    assert rising.real_yield_change_20d_bps == pytest.approx(25.0)
    assert rising.regime is RateRegime.RISING_REAL_YIELD

    # Exactly +25 bps curve AND exactly +10 bps real change -> BEAR_STEEPENER.
    steep = evaluate_rate_guard(
        _built_store(dgs10=4.25, dgs2=4.00, dfii10=(1.60, 1.50)), as_of=AS_OF
    )
    assert steep.slope_2s10s_bps == pytest.approx(25.0)
    assert steep.real_yield_change_20d_bps == pytest.approx(10.0)
    assert steep.regime is RateRegime.BEAR_STEEPENER
    steep_rows = _rows()
    apply_rate_guard(steep_rows, steep)
    _assert_blocked(steep_rows["TLT"], "rate_guard:bear_steepener")
    _assert_blocked(steep_rows["IEF"], "rate_guard:bear_steepener")
    _assert_untouched(steep_rows["LQD"])
    _assert_untouched(steep_rows["HYG"])

    # Exactly -25 bps curve AND exactly -10 bps real change -> BULL_FLATTENER.
    flat = evaluate_rate_guard(
        _built_store(dgs10=3.75, dgs2=4.00, dfii10=(1.40, 1.50)), as_of=AS_OF
    )
    assert flat.slope_2s10s_bps == pytest.approx(-25.0)
    assert flat.real_yield_change_20d_bps == pytest.approx(-10.0)
    assert flat.regime is RateRegime.BULL_FLATTENER
    # A bull flattener is not one of the defined blocking regimes.
    flat_rows = _rows()
    apply_rate_guard(flat_rows, flat)
    for row in flat_rows.values():
        _assert_untouched(row)

    # Exactly +50 bps HY OAS change -> CREDIT_STRESS.
    credit = evaluate_rate_guard(_built_store(hy_oas=(4.00, 3.50)), as_of=AS_OF)
    assert credit.hy_oas_change_20d_bps == pytest.approx(50.0)
    assert credit.regime is RateRegime.CREDIT_STRESS


def test_guard_reason_persisted_in_allocation_matrix() -> None:
    blocked = _target(
        "TLT",
        weight=0.0,
        guard_reason="rate_guard:stale",
        expected_return=None,
    )
    matrix = _matrix({"TLT": blocked, "AAA": _target("AAA")})

    payload = matrix.to_dict()
    assert payload["rows"]["TLT"]["guard_reason"] == "rate_guard:stale"
    assert payload["rows"]["AAA"]["guard_reason"] is None

    restored = AllocationMatrix.from_dict(json.loads(json.dumps(payload)))
    assert restored.as_of == AS_OF
    assert restored.get("TLT") is not None
    assert restored.get("TLT").guard_reason == "rate_guard:stale"
    assert restored.get("TLT").expected_return is None
    assert restored.get("TLT").target_weight == 0.0
    assert restored.get("AAA").guard_reason is None
    assert restored.get("AAA").target_weight == pytest.approx(0.10)


# ---------------------------------------------------------------------------
# Negative / adversarial cases
# ---------------------------------------------------------------------------


def test_inverted_curve_alone_is_not_a_block() -> None:
    # DGS2 (4.00) > DGS10 (3.50): a -50 bps curve with no real-yield move and
    # no credit widening is NOT one of the defined blocking regimes.
    store = _built_store(dgs10=3.50, dgs2=4.00)
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.slope_2s10s_bps == pytest.approx(-50.0)
    assert state.regime is RateRegime.NEUTRAL
    assert state.stale is False
    assert state.blocked_symbols == ()

    rows = _rows()
    apply_rate_guard(rows, state)
    for row in rows.values():
        _assert_untouched(row)


def test_missing_series_is_stale_not_neutral() -> None:
    store = _built_store(include_dfii10=False)
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.dfii10 is None
    assert state.real_yield_change_20d_bps is None
    assert state.stale is True
    assert "missing_series:DFII10" in state.reasons
    assert set(state.blocked_symbols) == set(_GUARDED)

    rows = _rows()
    apply_rate_guard(rows, state)
    for symbol in _GUARDED:
        _assert_blocked(rows[symbol], "rate_guard:stale")


def test_insufficient_change_history_is_stale() -> None:
    # 20 observations cannot produce a 20-observation change; the guard must
    # not silently substitute the earliest value or report the regime neutral.
    store = _built_store(n=20)
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.stale is True
    assert any(
        reason.startswith("insufficient_history:DFII10") for reason in state.reasons
    )
    assert any(
        reason.startswith("insufficient_history:BAMLH0A0HYM2")
        for reason in state.reasons
    )
    rows = _rows()
    apply_rate_guard(rows, state)
    for symbol in _GUARDED:
        _assert_blocked(rows[symbol], "rate_guard:stale")


def test_latest_knowable_revision_wins() -> None:
    # A second vintage of the SAME latest observation is published before as_of.
    # The guard must use it (latest knowable), not the first vintage.
    known_revision = PointInTimeRecord(
        event_time=LATEST_EVENT,
        available_at=AS_OF - timedelta(hours=1),
        source="fred",
        entity_id="DFII10",
        field="real_yield",
        value=2.00,
        revision_id="DFII10:known-revision",
    )
    store = _built_store(
        dfii10=(1.50, 1.50),
        extra_records=(known_revision,),
    )
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.dfii10 == pytest.approx(2.00)
    assert state.real_yield_change_20d_bps == pytest.approx(50.0)
    assert state.stale is False
    assert state.regime is RateRegime.RISING_REAL_YIELD


def test_same_day_timestamps_collapse_deterministically() -> None:
    # A daily FRED series can still deliver several timestamps inside one UTC
    # date (intraday publish, corrected snapshot, mixed-timezone feed). The
    # daily collapse must be a total order over the recorded stamps, otherwise
    # the 20-observation change -- and so the blocked set -- would depend on
    # record insertion order.
    #
    # The EARLIER same-day observation carries the HIGHER value (2.50) so this
    # test discriminates: a "largest value wins" collapse would report 2.50 and
    # a +100 bps move, while "latest stamp wins" reports 1.90 and +40 bps.
    earlier_same_day = PointInTimeRecord(
        event_time=LATEST_EVENT - timedelta(hours=4),
        available_at=AS_OF - timedelta(hours=2),
        source="fred",
        entity_id="DFII10",
        field="real_yield",
        value=2.50,
        revision_id="DFII10:intraday-earlier",
    )
    later_same_day = PointInTimeRecord(
        event_time=LATEST_EVENT + timedelta(hours=7),
        available_at=AS_OF - timedelta(minutes=30),
        source="fred",
        entity_id="DFII10",
        field="real_yield",
        value=1.90,
        revision_id="DFII10:intraday-later",
    )
    base = _build_records(dfii10=(1.50, 1.50))
    forward = [*base, earlier_same_day, later_same_day]
    reverse = [*reversed(base), later_same_day, earlier_same_day]

    state_forward = evaluate_rate_guard(forward, as_of=AS_OF)
    state_reverse = evaluate_rate_guard(reverse, as_of=AS_OF)

    # Identical state in both insertion orders (the full dataclass compares).
    assert state_forward == state_reverse

    # The later same-day stamp wins regardless of where it was inserted, and
    # the duplicate date consumes ONE observation slot, so the 20-observation
    # lookback still starts at the same prior date.
    assert state_forward.dfii10 == pytest.approx(1.90)
    assert state_forward.real_yield_change_20d_bps == pytest.approx(40.0)
    assert state_forward.stale is False
    assert state_forward.regime is RateRegime.RISING_REAL_YIELD

    # Same guarantee through a real PIT store, whose record map order follows
    # upsert order.
    store_forward = evaluate_rate_guard(_store(forward), as_of=AS_OF)
    store_reverse = evaluate_rate_guard(
        _store([*reverse, earlier_same_day, later_same_day]), as_of=AS_OF
    )
    assert store_forward == state_forward
    assert store_reverse == state_forward


def test_hy_oas_percent_to_bps_conversion_is_pinned_once() -> None:
    store = _built_store(hy_oas=(4.50, 3.90))
    state = evaluate_rate_guard(store, as_of=AS_OF)

    # FRED stores 4.50 percent, which is 450 bps -- not 4.5 bps and not 45000.
    assert state.hy_oas_bps == pytest.approx(450.0)
    assert state.hy_oas_change_20d_bps == pytest.approx(60.0)
    assert state.regime is RateRegime.CREDIT_STRESS


def test_hy_oas_level_alone_triggers_credit_stress() -> None:
    # A flat but extremely elevated OAS (650 bps) is credit stress even with a
    # zero 20-observation change.
    state = evaluate_rate_guard(_built_store(hy_oas=(6.50, 6.50)), as_of=AS_OF)
    assert state.hy_oas_bps == pytest.approx(650.0)
    assert state.hy_oas_change_20d_bps == pytest.approx(0.0)
    assert state.regime is RateRegime.CREDIT_STRESS

    rows = _rows()
    apply_rate_guard(rows, state)
    for symbol in _GUARDED:
        _assert_blocked(rows[symbol], "rate_guard:credit_stress")


def test_config_entity_field_naming_matches_series_ids() -> None:
    # The guard must accept records built with config.FRED_SERIES identities
    # (US10Y/yield, US10Y_REAL/real_yield, HY_OAS/spread_pct, ...).
    store = _built_store(naming="config", dfii10=(1.80, 1.50))
    state = evaluate_rate_guard(store, as_of=AS_OF)

    assert state.stale is False
    assert state.dgs10 == pytest.approx(4.10)
    assert state.dgs2 == pytest.approx(3.90)
    assert state.dfii10 == pytest.approx(1.80)
    assert state.real_yield_change_20d_bps == pytest.approx(30.0)
    assert state.regime is RateRegime.RISING_REAL_YIELD


def test_decision_timestamp_staleness_blocks_all() -> None:
    store = _built_store()
    later = AS_OF + timedelta(seconds=config.MAX_DATA_STALENESS_SECONDS + 1)
    state = evaluate_rate_guard(store, as_of=AS_OF, now=later)

    assert state.stale is True
    assert any(reason.startswith("decision_stale:") for reason in state.reasons)
    assert set(state.blocked_symbols) == set(_GUARDED)


# ---------------------------------------------------------------------------
# Invariants I3 (monotone in risk) and I5 (thresholds recorded in reports)
# ---------------------------------------------------------------------------

# Positive stress axes only: raising real-yield change, hy-OAS change or the
# 2s10s slope must never un-block a symbol. Negative/flattener slope is a
# separate regime, not "more stress", so it is deliberately absent here.
_REAL_YIELD_STRESS_LEVELS = (0.0, 5.0, 10.0, 15.0, 25.0, 30.0, 60.0)
_HY_OAS_STRESS_LEVELS = (0.0, 20.0, 50.0, 60.0)
_SLOPE_STRESS_LEVELS = (0.0, 30.0)


def _stress_state(
    *,
    real_yield_change_bps: float,
    hy_oas_change_bps: float,
    slope_bps: float,
) -> RateGuardState:
    """Evaluate a fresh, fully-populated fixture at one stress coordinate."""
    store = _built_store(
        dgs10=4.00 + slope_bps / 100.0,
        dgs2=4.00,
        dfii10=(1.50 + real_yield_change_bps / 100.0, 1.50),
        hy_oas=(3.50 + hy_oas_change_bps / 100.0, 3.50),
    )
    state = evaluate_rate_guard(store, as_of=AS_OF)
    assert state.stale is False
    return state


def test_rate_guard_monotone_in_stress() -> None:
    # I3: adding stress can only block more, never un-block. Every pair of
    # fixture states ordered componentwise on the positive stress axes must
    # satisfy blocked(more_stress) >= blocked(less_stress).
    states = {
        (real, hy, slope): _stress_state(
            real_yield_change_bps=real,
            hy_oas_change_bps=hy,
            slope_bps=slope,
        )
        for real in _REAL_YIELD_STRESS_LEVELS
        for hy in _HY_OAS_STRESS_LEVELS
        for slope in _SLOPE_STRESS_LEVELS
    }

    for (real_a, hy_a, slope_a), state_a in states.items():
        for (real_b, hy_b, slope_b), state_b in states.items():
            # Componentwise order only: B is "more stressed" than A when no
            # axis is lower. Lexicographic comparison would compare a credit
            # shock against a curve move and is not a stress ordering.
            if not (real_b >= real_a and hy_b >= hy_a and slope_b >= slope_a):
                continue
            less = set(state_a.blocked_symbols)
            more = set(state_b.blocked_symbols)
            assert less <= more, (
                f"added stress un-blocked {sorted(less - more)}: "
                f"{(real_a, hy_a, slope_a)} -> {(real_b, hy_b, slope_b)}"
            )
            for symbol in less:
                assert state_b.guard_reason(symbol) is not None

    # Explicit ladder through the documented regimes: each rung is a strict
    # superset of the previous one, ending in the fail-closed state.
    ladder = [
        ((0.0, 0.0, 0.0), RateRegime.NEUTRAL, set()),
        ((10.0, 0.0, 30.0), RateRegime.BEAR_STEEPENER, {"TLT", "IEF"}),
        (
            (25.0, 0.0, 30.0),
            RateRegime.RISING_REAL_YIELD,
            {"TLT", "IEF", "LQD"},
        ),
        ((25.0, 50.0, 30.0), RateRegime.CREDIT_STRESS, set(_GUARDED)),
        ((60.0, 60.0, 30.0), RateRegime.CREDIT_STRESS, set(_GUARDED)),
    ]
    previous: set[str] = set()
    for (real, hy, slope), expected_regime, expected_blocked in ladder:
        state = states[(real, hy, slope)]
        assert state.regime is expected_regime
        assert set(state.blocked_symbols) == expected_blocked
        assert previous <= expected_blocked
        previous = expected_blocked

    # The most stressed macro state plus a missing series is still the strict
    # superset: fail-closed staleness cannot un-block anything.
    stale_state = evaluate_rate_guard(
        _built_store(
            dgs10=4.60,
            dgs2=4.00,
            include_dfii10=False,
            hy_oas=(4.10, 3.50),
        ),
        as_of=AS_OF,
    )
    assert stale_state.stale is True
    assert set(stale_state.blocked_symbols) == set(_GUARDED)
    assert previous <= set(stale_state.blocked_symbols)


def test_rate_guard_thresholds_dict_records_config_for_replay() -> None:
    # I5: the thresholds live in config and must be recordable verbatim by the
    # replay/ablation reports (SPEC-W2-07/08).
    expected_keys = {
        "RATE_GUARD_HY_OAS_CHANGE_BPS",
        "RATE_GUARD_HY_OAS_LEVEL_BPS",
        "RATE_GUARD_REAL_YIELD_CHANGE_BPS",
        "RATE_GUARD_STEEPENER_SLOPE_BPS",
        "RATE_GUARD_STEEPENER_REAL_YIELD_CHANGE_BPS",
        "RATE_GUARD_FLATTENER_SLOPE_BPS",
        "RATE_GUARD_FLATTENER_REAL_YIELD_CHANGE_BPS",
        "RATE_GUARD_LOOKBACK_TRADING_DAYS",
        "RATE_GUARD_MAX_SERIES_AGE_HOURS",
    }
    thresholds = rate_guard_thresholds_dict()
    assert set(thresholds) == expected_keys
    # JSON-serialisable without loss: reports embed this dict as-is.
    assert json.loads(json.dumps(thresholds)) == thresholds
    assert all(isinstance(value, float) for value in thresholds.values())

    # Pinned spec values (inclusive boundaries documented in SPEC-W2-03).
    assert thresholds["RATE_GUARD_HY_OAS_CHANGE_BPS"] == pytest.approx(50.0)
    assert thresholds["RATE_GUARD_HY_OAS_LEVEL_BPS"] == pytest.approx(600.0)
    assert thresholds["RATE_GUARD_REAL_YIELD_CHANGE_BPS"] == pytest.approx(25.0)
    assert thresholds["RATE_GUARD_STEEPENER_SLOPE_BPS"] == pytest.approx(25.0)
    assert thresholds["RATE_GUARD_STEEPENER_REAL_YIELD_CHANGE_BPS"] == pytest.approx(
        10.0
    )
    assert thresholds["RATE_GUARD_FLATTENER_SLOPE_BPS"] == pytest.approx(-25.0)
    assert thresholds["RATE_GUARD_FLATTENER_REAL_YIELD_CHANGE_BPS"] == pytest.approx(
        -10.0
    )
    assert thresholds["RATE_GUARD_LOOKBACK_TRADING_DAYS"] == pytest.approx(20.0)
    assert thresholds["RATE_GUARD_MAX_SERIES_AGE_HOURS"] == pytest.approx(72.0)

    # A copy per call: a caller cannot corrupt a later report.
    thresholds["RATE_GUARD_REAL_YIELD_CHANGE_BPS"] = 999.0
    assert rate_guard_thresholds_dict()["RATE_GUARD_REAL_YIELD_CHANGE_BPS"] == (
        pytest.approx(25.0)
    )


def test_rate_guard_threshold_ablation_is_reported(monkeypatch) -> None:
    # The recorded dict must describe the thresholds ACTUALLY in force, so an
    # ablation that raises the real-yield threshold is both visible in the
    # report and consistent with the regime the guard then produces.
    baseline = rate_guard_thresholds_dict()
    baseline_state = _stress_state(
        real_yield_change_bps=30.0, hy_oas_change_bps=0.0, slope_bps=20.0
    )
    assert baseline_state.regime is RateRegime.RISING_REAL_YIELD
    assert set(baseline_state.blocked_symbols) == {"TLT", "IEF", "LQD"}

    monkeypatch.setattr(config, "RATE_GUARD_REAL_YIELD_CHANGE_BPS", 40.0)
    ablated = rate_guard_thresholds_dict()
    assert ablated["RATE_GUARD_REAL_YIELD_CHANGE_BPS"] == pytest.approx(40.0)
    assert ablated != baseline

    ablated_state = _stress_state(
        real_yield_change_bps=30.0, hy_oas_change_bps=0.0, slope_bps=20.0
    )
    assert ablated_state.real_yield_change_20d_bps == pytest.approx(30.0)
    assert ablated_state.regime is RateRegime.NEUTRAL
    assert ablated_state.blocked_symbols == ()


def test_stale_precedes_regime_in_guard_reason() -> None:
    # Even a credit-stress classification cannot override the fail-closed
    # reason required by I2: stale always reports "rate_guard:stale".
    state = RateGuardState(
        regime=RateRegime.CREDIT_STRESS,
        dgs10=4.0,
        dgs2=3.9,
        dfii10=1.5,
        hy_oas_bps=700.0,
        slope_2s10s_bps=10.0,
        real_yield_change_20d_bps=0.0,
        as_of=AS_OF,
        stale=True,
        reasons=("stale_series:DGS10",),
        hy_oas_change_20d_bps=0.0,
    )
    rows = _rows()
    apply_rate_guard(rows, state)
    for symbol in _GUARDED:
        _assert_blocked(rows[symbol], "rate_guard:stale")


# ---------------------------------------------------------------------------
# Strategist integration
# ---------------------------------------------------------------------------


class _StrategistStore:
    """Fake interday store that ALSO exposes PIT macro records."""

    def __init__(self, records, frame: pd.DataFrame, returns: pd.DataFrame) -> None:
        self._frame = frame
        self._returns = returns
        self._by_key = {
            (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id): rec
            for rec in records
        }

    def build_interday_snapshot(self, *, universe, as_of, news_tau):
        frame = self._frame.reindex(list(universe)).fillna(0.0)
        return FeatureSnapshot(
            frame=frame,
            as_of=as_of,
            horizon="interday",
            lineage={"as_of": as_of.isoformat()},
        )

    def return_panel(self, *, universe, as_of, lookback_days):
        return self._returns[[c for c in universe if c in self._returns.columns]]


def _make_strategist(
    tmp_path,
    records: list[PointInTimeRecord],
) -> InterdayStrategist:
    rng = np.random.default_rng(3)
    index = pd.date_range("2025-09-01", periods=150, freq="D", tz="UTC")
    returns = pd.DataFrame(
        {
            "TLT": rng.normal(0.0002, 0.008, size=150),
            "AAA": rng.normal(0.001, 0.01, size=150),
            "HDG": rng.normal(0.0, 0.01, size=150),
        },
        index=index,
    )
    frame = pd.DataFrame(
        {"ret_63": [0.05, 0.05, 0.0]}, index=["TLT", "AAA", "HDG"]
    )
    cfg = StrategistConfig(
        core_universe=("TLT", "AAA"),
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
        use_max_sharpe=False,
    )
    return InterdayStrategist(
        config=cfg,
        feature_store=_StrategistStore(records, frame, returns),
        model_registry=None,
        state_path=str(tmp_path / "strategist_state.json"),
    )


def test_generate_allocation_applies_rate_guard(tmp_path) -> None:
    records = _build_records(dfii10=(1.80, 1.50), dgs10=4.20, dgs2=4.00)
    matrix = _make_strategist(tmp_path, records).generate_allocation(as_of=AS_OF)

    tlt = matrix.get("TLT")
    assert tlt is not None
    assert tlt.target_weight == 0.0
    assert tlt.min_weight == 0.0
    assert tlt.max_weight == 0.0
    assert tlt.direction_bias == "flat"
    assert tlt.expected_return is None
    assert tlt.guard_reason == "rate_guard:rising_real_yield"
    assert matrix.diagnostics["rate_guard_regime"] == "rising_real_yield"
    assert matrix.diagnostics["rate_guard_stale"] == "false"
    assert "TLT" in str(matrix.diagnostics["rate_guard_blocked_symbols"])

    # The guard is additive: unguarded rows are untouched.
    assert matrix.get("AAA").guard_reason is None


def test_strategist_rate_guard_can_be_disabled(tmp_path, monkeypatch) -> None:
    # The ablation escape hatch disables the gate; the row must then keep its
    # model-backed expected return and carry no guard reason. The macro state is
    # deliberately hostile so only the flag can explain the difference.
    monkeypatch.setattr(config, "RATE_GUARD_ENABLED", False)
    records = _build_records(dfii10=(1.80, 1.50), dgs10=4.20, dgs2=4.00)
    matrix = _make_strategist(tmp_path, records).generate_allocation(as_of=AS_OF)

    tlt = matrix.get("TLT")
    assert tlt is not None
    assert tlt.guard_reason is None
    assert tlt.expected_return is not None
    assert "rate_guard_regime" not in matrix.diagnostics
