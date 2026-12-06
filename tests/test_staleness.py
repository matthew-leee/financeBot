"""SPEC-W1-10 (P0-C) -- data staleness and unknown broker telemetry fail closed.

Required tests:

* ``::test_missing_timestamps_are_stale`` -- no usable timestamp yields
  ``>= MAX_DATA_STALENESS_SECONDS + 1`` (never ``0``).
* ``::test_unknown_order_count_blocks_entries`` -- the ``-1`` sentinel is
  ``limit_reached``: it sets ``degraded`` and refuses new exposure.
* ``::test_unknown_api_error_rate_is_one`` -- unknown error rate is ``1.0``.

Adversarial additions: brokers that raise, return bools/floats/strings/negative
counts, a ``list_open_orders``-only broker, non-finite error rates, clock skew,
and the end-to-end risk-machine consequence (FREEZE, never NORMAL).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import config
from src.data import FeatureSnapshot, PointInTimeRecord
from src.guardrails import RiskLimits, RiskState, RiskStateMachine
from src.strategist import AllocationMatrix, TargetAllocation
from src.tactical_executor import TacticalExecutor
from tests.conftest import MockBroker

NOW = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------

class _BrokerWithTelemetry(MockBroker):
    def __init__(self, *, open_orders=0, error_rate=0.0, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = open_orders
        self.api_error_rate = error_rate


class _BrokerRaisingOpenOrders(MockBroker):
    def get_open_order_count(self):
        raise RuntimeError("orders endpoint exploded")


class _BrokerRaisingErrorRate(MockBroker):
    def get_api_error_rate(self):
        raise RuntimeError("rate endpoint exploded")


class _BrokerListOpenOrders(MockBroker):
    def __init__(self, orders, **kwargs) -> None:
        super().__init__(**kwargs)
        self._orders = orders

    def list_open_orders(self):
        return list(self._orders)


class _BrokerListOpenOrdersRaising(MockBroker):
    def list_open_orders(self):
        raise RuntimeError("list failed")


class _BrokerDegradedOrders(MockBroker):
    open_orders_ok = False


class _PortfolioManagerWithRate:
    def __init__(self, rate) -> None:
        self.api_error_rate = rate


class _Store:
    """Feature store double with no freshness surface by default."""

    def __init__(self, records: list[PointInTimeRecord] | None = None) -> None:
        self._by_key = {
            (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id): rec
            for rec in (records or [])
        }

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        rows = {
            sym: {
                "last_price": 100.0,
                "price_age_seconds": 0.0,
                # A REAL 5 bps book around 100.0 plus its own age: the entry
                # hurdle accepts nothing less (SPEC-W2-04 I3).
                "bid": 100.0 * (1.0 - 5.0 / 2.0 / 10_000.0),
                "ask": 100.0 * (1.0 + 5.0 / 2.0 / 10_000.0),
                "quote_age_seconds": 0.0,
                "spread_bps": 5.0,
                "vwap_distance": 0.0,
                "order_flow_imbalance": 0.0,
                "volume_percentile": 0.5,
            }
            for sym in symbols
        }
        return FeatureSnapshot(
            frame=pd.DataFrame.from_dict(rows, orient="index"),
            as_of=as_of,
            horizon="intraday",
            lineage={},
        )


class _Snap:
    def __init__(self, equity=1000.0) -> None:
        self.equity = equity
        self.positions = {}
        self.internal_weights = {}
        self.gross_exposure = 0.0
        self.net_exposure = 0.0
        self.realized_pnl = 0.0
        self.unrealized_pnl = 0.0

    def weight(self, symbol):  # pragma: no cover - unused here
        return 0.0


class _ValidRegistry:
    """In-memory ``ModelRegistry`` double with a callable ``verify()``.

    ``TacticalExecutor`` refuses to construct without one (SPEC-W1-07).
    """

    def verify(self, required_roles) -> None:
        return None


def _executor(
    tmp_path,
    *,
    broker=None,
    store=None,
    portfolio_manager=None,
    risk_machine=None,
    equity_curve_path=None,
) -> TacticalExecutor:
    return TacticalExecutor(
        strategist=None,
        portfolio_manager=portfolio_manager,
        feature_store=store if store is not None else _Store(),
        risk_machine=risk_machine
        if risk_machine is not None
        else RiskStateMachine(
            limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
        ),
        broker=broker,
        model_registry=_ValidRegistry(),
        equity_curve_path=str(
            equity_curve_path
            if equity_curve_path is not None
            else tmp_path / "equity_curve.jsonl"
        ),
    )


# ---------------------------------------------------------------------------
# Required: staleness
# ---------------------------------------------------------------------------

def test_missing_timestamps_are_stale(tmp_path) -> None:
    executor = _executor(tmp_path, store=_Store())

    staleness = executor._data_staleness_seconds(_Snap(), NOW)

    # Fail CLOSED: no timestamp is not "fresh".
    assert staleness >= int(config.MAX_DATA_STALENESS_SECONDS) + 1


def test_only_future_records_are_still_stale(tmp_path) -> None:
    future = PointInTimeRecord(
        event_time=NOW + timedelta(hours=1),
        available_at=NOW + timedelta(hours=1),
        source="alpaca",
        entity_id="AAA",
        field="close",
        value=100.0,
        revision_id="future",
    )
    executor = _executor(tmp_path, store=_Store([future]))

    assert (
        executor._data_staleness_seconds(_Snap(), NOW)
        >= int(config.MAX_DATA_STALENESS_SECONDS) + 1
    )


def test_known_timestamps_report_their_age(tmp_path) -> None:
    record = PointInTimeRecord(
        event_time=NOW - timedelta(minutes=5),
        available_at=NOW - timedelta(minutes=5),
        source="alpaca",
        entity_id="AAA",
        field="close",
        value=100.0,
        revision_id="r1",
    )
    executor = _executor(tmp_path, store=_Store([record]))

    assert executor._data_staleness_seconds(_Snap(), NOW) == pytest.approx(300)


def test_newest_timestamp_wins(tmp_path) -> None:
    old = PointInTimeRecord(
        event_time=NOW - timedelta(hours=2),
        available_at=NOW - timedelta(hours=2),
        source="alpaca",
        entity_id="AAA",
        field="close",
        value=100.0,
        revision_id="old",
    )
    fresh = PointInTimeRecord(
        event_time=NOW - timedelta(seconds=30),
        available_at=NOW - timedelta(seconds=30),
        source="alpaca",
        entity_id="BBB",
        field="close",
        value=50.0,
        revision_id="fresh",
    )
    executor = _executor(tmp_path, store=_Store([old, fresh]))

    assert executor._data_staleness_seconds(_Snap(), NOW) == pytest.approx(30)


def _equity_record(at: datetime) -> PointInTimeRecord:
    return PointInTimeRecord(
        event_time=at,
        available_at=at,
        source="alpaca",
        entity_id="AAA",
        field="close",
        value=100.0,
        revision_id=f"alpaca:AAA:{at.isoformat()}",
    )


def test_allocation_age_does_not_drive_market_data_staleness(tmp_path) -> None:
    # SPEC-W7-01 reviewer B1: only EQUITY bars may age the entry gate. A
    # 2-hour-old allocation has its own dedicated ALLOCATION_STALE_SECONDS
    # (26h) gate; aging it here would freeze fresh entries at 45 minutes
    # (3 * MAX_DATA_STALENESS_SECONDS == 2700s).
    executor = _executor(
        tmp_path, store=_Store([_equity_record(NOW - timedelta(seconds=42))])
    )
    executor._allocation = AllocationMatrix(
        as_of=NOW - timedelta(hours=2),
        rows={},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )

    assert executor._data_staleness_seconds(_Snap(), NOW) == pytest.approx(42)


def test_future_allocation_never_makes_staleness_negative(tmp_path) -> None:
    # A skew between the allocation clock and wall clock must not leak into the
    # market-data metric at all: the fresh equity bar defines the age.
    executor = _executor(
        tmp_path, store=_Store([_equity_record(NOW - timedelta(seconds=10))])
    )
    executor._allocation = AllocationMatrix(
        as_of=NOW + timedelta(minutes=5),
        rows={},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )

    assert executor._data_staleness_seconds(_Snap(), NOW) == pytest.approx(10)


def test_naive_allocation_timestamp_does_not_affect_staleness(tmp_path) -> None:
    # SPEC-W7-01 reviewer B1: the allocation is no longer parsed by this
    # metric. It stays covered by the dedicated 26h gate, which coerces its
    # own timestamp; the entry age here comes from the equity bar.
    executor = _executor(
        tmp_path, store=_Store([_equity_record(NOW - timedelta(seconds=10))])
    )
    executor._allocation = AllocationMatrix(
        as_of=(NOW - timedelta(hours=3)).replace(tzinfo=None),
        rows={},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )

    assert executor._data_staleness_seconds(_Snap(), NOW) == pytest.approx(10)


def test_no_equity_bar_is_stale_even_with_a_fresh_allocation(tmp_path) -> None:
    # SPEC-W7-01 reviewer B1: an allocation is NOT a substitute price source.
    # Without an equity bar the book fails CLOSED (never "fresh").
    executor = _executor(tmp_path, store=_Store())
    executor._allocation = AllocationMatrix(
        as_of=NOW,
        rows={},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )

    assert (
        executor._data_staleness_seconds(_Snap(), NOW)
        >= int(config.MAX_DATA_STALENESS_SECONDS) + 1
    )


# ---------------------------------------------------------------------------
# Required: unknown open-order count
# ---------------------------------------------------------------------------

def test_unknown_order_count_returns_sentinel_and_degrades(tmp_path) -> None:
    broker = MockBroker()  # no open-order telemetry at all
    executor = _executor(tmp_path, broker=broker)

    assert executor._open_order_count() == -1
    assert executor.degraded is True


def test_known_order_count_is_reported(tmp_path) -> None:
    executor = _executor(tmp_path, broker=_BrokerWithTelemetry(open_orders=3))

    assert executor._open_order_count() == 3
    assert executor.degraded is False


def test_list_open_orders_only_broker_is_supported(tmp_path) -> None:
    broker = _BrokerListOpenOrders([object(), object()])
    # `MockBroker` has no open_order_count/get_open_order_count, so the
    # `list_open_orders` fallback is what answers.
    executor = _executor(tmp_path, broker=broker)

    assert executor._open_order_count() == 2


@pytest.mark.parametrize(
    "value", [True, False, -1, 2.5, "3", None, float("nan"), float("inf")]
)
def test_invalid_order_count_is_unknown(tmp_path, value) -> None:
    broker = _BrokerWithTelemetry()
    broker.open_order_count = value
    executor = _executor(tmp_path, broker=broker)

    assert executor._open_order_count() == -1
    assert executor.degraded is True


def test_raising_order_count_is_unknown(tmp_path) -> None:
    executor = _executor(tmp_path, broker=_BrokerRaisingOpenOrders())

    assert executor._open_order_count() == -1
    assert executor.degraded is True


def test_raising_list_open_orders_is_unknown(tmp_path) -> None:
    executor = _executor(tmp_path, broker=_BrokerListOpenOrdersRaising())

    assert executor._open_order_count() == -1
    assert executor.degraded is True


def test_degraded_open_order_telemetry_is_unknown(tmp_path) -> None:
    executor = _executor(tmp_path, broker=_BrokerDegradedOrders())

    assert executor._open_order_count() == -1
    assert executor.degraded is True


def test_unknown_order_count_blocks_entries(tmp_path, capsys) -> None:
    broker = MockBroker(equity=1000.0)  # -> -1 sentinel
    store = _Store()
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    executor = _executor(tmp_path, broker=broker, store=store, risk_machine=risk)

    from src.fifo import FIFOInventory
    from src.portfolio_manager import PortfolioManager

    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    executor.portfolio_manager = pm
    executor._allocation = AllocationMatrix(
        as_of=NOW,
        rows={
            "AAA": TargetAllocation(
                symbol="AAA",
                target_weight=0.10,
                min_weight=0.0,
                max_weight=0.15,
                direction_bias="long",
                volatility_ceiling=0.12,
                rebalance_priority=0.1,
                horizon_days=1,
                as_of=NOW,
                expected_return=0.05,
            )
        },
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )
    # Priming metrics is what sets the -1 sentinel from the (unknown) broker.
    executor.build_risk_metrics(pm.snapshot(), [], now=NOW)
    capsys.readouterr()

    intent = executor.process_symbol(
        symbol="AAA",
        allocation=executor._allocation,
        risk_decision=risk.permissions_for_state(RiskState.NORMAL),
        now=NOW,
    )

    assert intent is None
    assert "limit_reached" in capsys.readouterr().out
    assert executor._last_open_order_count == -1


# ---------------------------------------------------------------------------
# Required: unknown API error rate
# ---------------------------------------------------------------------------

def test_unknown_api_error_rate_is_one(tmp_path) -> None:
    executor = _executor(tmp_path, broker=MockBroker())

    assert executor._api_error_rate() == 1.0


def test_api_error_rate_from_broker_is_clamped(tmp_path) -> None:
    executor = _executor(tmp_path, broker=_BrokerWithTelemetry(error_rate=0.25))
    assert executor._api_error_rate() == pytest.approx(0.25)
    assert executor.degraded is False


def test_out_of_range_api_error_rate_is_one_not_clamped_to_zero(tmp_path) -> None:
    """Reviewer gap: a negative rate used to be clamped to a PERFECT 0.0.

    Out-of-range telemetry is corrupt, not healthy: it must fail closed exactly
    like an unknown rate (``1.0`` + ``degraded``), never look like a clean API.
    """
    for rate in (-2.0, -1e-9, 7.5, 1e9):
        executor = _executor(tmp_path, broker=_BrokerWithTelemetry(error_rate=rate))

        assert executor._api_error_rate() == 1.0
        assert executor.degraded is True


def test_negative_api_error_rate_is_one(tmp_path) -> None:
    executor = _executor(tmp_path, broker=_BrokerWithTelemetry(error_rate=-2.0))

    assert executor._api_error_rate() == 1.0


@pytest.mark.parametrize("rate", [None, float("nan"), float("inf"), "high", True])
def test_non_finite_api_error_rate_is_one(tmp_path, rate) -> None:
    executor = _executor(tmp_path, broker=_BrokerWithTelemetry(error_rate=rate))

    assert executor._api_error_rate() == 1.0


def test_raising_api_error_rate_is_one(tmp_path) -> None:
    executor = _executor(tmp_path, broker=_BrokerRaisingErrorRate())

    assert executor._api_error_rate() == 1.0


def test_api_error_rate_falls_back_to_portfolio_manager(tmp_path) -> None:
    executor = _executor(
        tmp_path,
        broker=MockBroker(),
        portfolio_manager=_PortfolioManagerWithRate(0.5),
    )

    assert executor._api_error_rate() == pytest.approx(0.5)


def test_portfolio_manager_none_error_rate_is_one(tmp_path) -> None:
    executor = _executor(
        tmp_path,
        broker=MockBroker(),
        portfolio_manager=_PortfolioManagerWithRate(None),
    )

    assert executor._api_error_rate() == 1.0


# ---------------------------------------------------------------------------
# End-to-end consequence: unknown telemetry can never look NORMAL
# ---------------------------------------------------------------------------

def test_unknown_telemetry_freezes_new_entries(tmp_path) -> None:
    broker = MockBroker(equity=1000.0)  # no order count, no error rate
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    executor = _executor(tmp_path, broker=broker, risk_machine=risk)

    metrics = executor.build_risk_metrics(_Snap(1000.0), [], now=NOW)
    decision = risk.evaluate(metrics)

    assert metrics.open_order_count == -1
    assert metrics.api_error_rate == 1.0
    assert decision.state == RiskState.FREEZE_NEW_ENTRIES
    assert "unknown" in decision.reason or "critical" in decision.reason


def test_known_telemetry_can_be_normal(tmp_path) -> None:
    broker = _BrokerWithTelemetry(open_orders=0, error_rate=0.0, equity=1000.0)
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    curve_path = str(tmp_path / "equity_curve.jsonl")
    with open(curve_path, "w", encoding="utf-8") as fh:
        import json

        fh.write(
            json.dumps(
                {
                    "ts": (NOW - timedelta(hours=config.ROLLING_PNL_WINDOW_HOURS)).isoformat(),
                    "equity": 1000.0,
                }
            )
            + "\n"
        )
    executor = _executor(
        tmp_path,
        broker=broker,
        risk_machine=risk,
        equity_curve_path=curve_path,
        store=_Store([_equity_record(NOW)]),
    )
    executor._allocation = AllocationMatrix(
        as_of=NOW,
        rows={},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )

    metrics = executor.build_risk_metrics(_Snap(1000.0), [], now=NOW)
    decision = risk.evaluate(metrics)

    assert metrics.open_order_count == 0
    assert metrics.api_error_rate == 0.0  # a genuinely reported clean API
    assert metrics.rolling_window_complete is True
    assert metrics.data_staleness_seconds == 0
    assert decision.state == RiskState.NORMAL
