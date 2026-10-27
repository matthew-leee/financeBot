from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import config
from src.data import FeatureSnapshot
from src.fifo import FIFOInventory
from src.guardrails import RiskLimits, RiskState, RiskStateMachine
from src.portfolio_manager import PortfolioManager
from src.strategist import AllocationMatrix, TargetAllocation
from src.tactical_executor import (
    TacticalExecutor,
    convert_weight_delta_to_order_intent,
)
from tests.conftest import FakeBrokerPosition, MockBroker

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
# A complete 24h window: the anchor sits exactly at now - ROLLING_PNL_WINDOW_HOURS.
_ANCHOR_EQUITY = 1000.0


class _TelemetryBroker(MockBroker):
    """`MockBroker` + the risk telemetry the executor requires (SPEC-W1-10).

    The executor fails closed on an UNKNOWN open-order count / API error rate,
    so a broker double used for entry-path tests must report both honestly.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = 0
        self.api_error_rate = 0.0


@pytest.fixture
def mock_broker() -> _TelemetryBroker:
    return _TelemetryBroker()


class _FakeIntradayStore:
    def __init__(
        self,
        prices: dict[str, float],
        *,
        price_age_seconds: float = 0.0,
        records: list | None = None,
    ) -> None:
        self._prices = prices
        self._price_age_seconds = price_age_seconds
        # Point-in-time records, keyed like the real store, so the daily-close
        # fallback path can be exercised (`_by_key` is the store's contract).
        self._by_key = {
            (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id): rec
            for rec in (records or [])
        }

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        rows = {}
        for sym in symbols:
            rows[sym] = {
                "last_price": self._prices.get(sym, 100.0),
                "price_age_seconds": self._price_age_seconds,
                "spread_bps": 5.0,
                "vwap_distance": 0.0,
                "order_flow_imbalance": 0.0,
                "volume_percentile": 0.5,
            }
        frame = pd.DataFrame.from_dict(rows, orient="index")
        return FeatureSnapshot(frame=frame, as_of=as_of, horizon="intraday", lineage={})


class _FakeStrategist:
    def __init__(self, matrix: AllocationMatrix, model_registry=None) -> None:
        self._matrix = matrix
        self.model_registry = model_registry

    def generate_allocation(self, *, as_of):
        return self._matrix


class _ValidRegistry:
    """In-memory stand-in for ``ModelRegistry`` with a callable ``verify()``.

    ``TacticalExecutor`` MANDATES a registry exposing ``verify()`` (SPEC-W1-07):
    every construction site in these tests passes one.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def verify(self, required_roles) -> None:
        self.calls.append(tuple(required_roles))


class _FailingRegistry:
    def verify(self, required_roles):
        raise RuntimeError(f"missing roles: {required_roles}")


def _write_curve(path: str, samples: list[tuple[datetime, float]]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for ts, equity in samples:
            fh.write(json.dumps({"ts": ts.isoformat(), "equity": equity}) + "\n")


def _alloc(rows: dict[str, TargetAllocation]) -> AllocationMatrix:
    return AllocationMatrix(
        as_of=NOW,
        rows=rows,
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )


def _target(
    symbol,
    w,
    *,
    expected_return: float | None = 0.05,
    horizon_days: int = 1,
    as_of: datetime | None = NOW,
) -> TargetAllocation:
    # Healthy default edge (500bps) so entry-path tests exercise sizing/caps,
    # not the horizon-scaled gate -- which gets its own dedicated tests below.
    band = max(abs(w) * 0.25, 0.005)
    return TargetAllocation(
        symbol=symbol,
        target_weight=w,
        min_weight=w - band,
        max_weight=w + band,
        direction_bias="long" if w > 0 else "flat",
        volatility_ceiling=0.12,
        rebalance_priority=abs(w),
        horizon_days=horizon_days,
        as_of=as_of if as_of is not None else NOW,
        expected_return=expected_return,
    )


def _executor(
    tmp_path,
    broker,
    matrix,
    prices,
    *,
    model_registry=None,
    prime_telemetry: bool = True,
    price_age_seconds: float = 0.0,
    equity_curve_path: str | None = None,
):
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    curve_path = equity_curve_path or str(tmp_path / "equity_curve.jsonl")
    if equity_curve_path is None:
        anchor_ts = NOW - timedelta(hours=config.ROLLING_PNL_WINDOW_HOURS)
        _write_curve(curve_path, [(anchor_ts, _ANCHOR_EQUITY)])
    executor = TacticalExecutor(
        strategist=_FakeStrategist(
            matrix,
            model_registry=(
                model_registry if model_registry is not None else _ValidRegistry()
            ),
        ),
        portfolio_manager=pm,
        feature_store=_FakeIntradayStore(prices, price_age_seconds=price_age_seconds),
        risk_machine=risk,
        broker=broker,
        equity_curve_path=curve_path,
    )
    if prime_telemetry:
        # Exactly what `run_once` does before processing symbols: unknown
        # telemetry (-> -1 / None) fails closed and would deny every entry.
        executor.build_risk_metrics(pm.snapshot(), [], now=NOW)
    return executor, pm, risk


def test_orphaned_hedge_in_universe_and_exits(tmp_path, mock_broker) -> None:
    # Allocation controls AAA only; broker still holds a stale HDG hedge.
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="HDG", qty=1.0, market_value=50.0, avg_entry_price=50.0)]
    )
    executor, pm, _ = _executor(tmp_path, mock_broker, matrix, {"HDG": 50.0, "AAA": 100.0})

    universe = executor.build_processing_universe(matrix)
    assert "HDG" in universe  # orphaned hedge is always seen

    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="HDG", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is not None
    assert intent.side == "sell"  # exits the orphaned hedge toward zero
    assert intent.reduce_only is True


def test_process_symbol_reapplies_max_position_size(tmp_path, mock_broker) -> None:
    # A greedy 0.5 target on $1000 equity would be $500; hard cap is $5.
    matrix = _alloc({"AAA": _target("AAA", 0.5)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, pm, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})

    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is not None
    notional = intent.quantity * 100.0
    assert notional <= config.MAX_POSITION_SIZE + 1e-9


def test_freeze_blocks_new_entry(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, pm, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})

    decision = executor.risk_machine.permissions_for_state(RiskState.FREEZE_NEW_ENTRIES)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is None  # opening a new position is an exposure increase -> blocked


def test_convert_weight_delta_hard_caps_notional() -> None:
    class _Snap:
        equity = 1000.0

        def weight(self, symbol):
            return 0.0

    from src.tactical_executor import TacticalSignal

    signal = TacticalSignal(
        symbol="AAA", action="buy", urgency=1.0, confidence=1.0, limit_price=None, reason="x"
    )
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA", delta_weight=0.9, snapshot=_Snap(), latest_price=50.0, signal=signal
    )
    assert intent is not None
    assert intent.quantity * 50.0 <= config.MAX_POSITION_SIZE + 1e-9


def test_kill_process_raises_system_exit(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, pm, risk = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})

    # Force the risk machine into KILL via a catastrophic metric on evaluate.
    def _kill_eval(metrics):
        return risk.permissions_for_state(RiskState.KILL_PROCESS)

    risk.evaluate = _kill_eval  # type: ignore[assignment]
    with pytest.raises(SystemExit):
        executor.run_once(now=NOW)
    assert mock_broker.cancel_all_called == 1


def test_kill_process_persists_the_breaker_trip_before_exit(tmp_path, mock_broker) -> None:
    """SPEC-W1-14 I1: the trip must be durable BEFORE ``SystemExit``.

    A restart loop (``Restart=on-failure``) may only be safe because the
    quarantine is already on disk; exiting without recording it re-arms live
    trading with no memory of the loss that tripped the breaker.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, risk = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})

    def _kill_eval(metrics):
        return risk.permissions_for_state(RiskState.KILL_PROCESS)

    risk.evaluate = _kill_eval  # type: ignore[assignment]
    with pytest.raises(SystemExit):
        executor.run_once(now=NOW)

    persisted = json.loads((tmp_path / "risk.json").read_text(encoding="utf-8"))
    assert persisted["state"] == RiskState.KILL_PROCESS.value
    breaker = persisted["breaker"]
    assert breaker["trip_count"] == 1
    assert breaker["tripped_at"] == NOW.isoformat()
    # The rolling 24h PnL the risk machine just evaluated (flat curve here).
    assert breaker["last_pnl"] == pytest.approx(0.0)
    assert breaker["last_limit"] == pytest.approx(float(config.DAILY_LOSS_LIMIT))
    assert breaker["quarantine_until"] > breaker["tripped_at"]
    # The reason the risk machine gave survives the restart (F3).
    assert breaker["trip_reason"] == RiskState.KILL_PROCESS.value
    # Orders are cancelled only after the trip is durable.
    assert mock_broker.cancel_all_called == 1


def test_kill_with_unknown_rolling_pnl_persists_none_not_zero_and_retains_reason(
    tmp_path, mock_broker
) -> None:
    """SPEC-W1-14 / F3: an unknown 24h PnL must stay UNKNOWN in the forensics.

    A kill can fire from a non-PnL condition (drawdown, invalid model artifact,
    broker down). The trip block used to flatten ``rolling_24h_pnl=None`` into
    ``0.0``, so the persisted breaker claimed "the account was flat" -- a false
    fact that hid the real reason from the next operator. ``None`` -> JSON
    ``null`` and the risk decision's ``reason`` -> ``trip_reason``.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    # No equity history at all: the rolling 24h PnL is genuinely unknown.
    curve_path = str(tmp_path / "empty_curve.jsonl")
    _write_curve(curve_path, [])
    executor, _, risk = _executor(
        tmp_path, mock_broker, matrix, {"AAA": 100.0}, equity_curve_path=curve_path
    )

    from src.guardrails import RiskDecision

    kill_reason = "model artifacts invalid during live trading"

    def _kill_eval(metrics):
        assert metrics.rolling_24h_pnl is None
        return RiskDecision(
            state=RiskState.KILL_PROCESS,
            previous_state=RiskState.NORMAL,
            reason=kill_reason,
            allow_new_entries=False,
            allow_increase_exposure=False,
            allow_reduce_exposure=False,
            force_liquidation=False,
            kill_process=True,
        )

    risk.evaluate = _kill_eval  # type: ignore[assignment]

    with pytest.raises(SystemExit):
        executor.run_once(now=NOW)

    breaker = json.loads(
        (tmp_path / "risk.json").read_text(encoding="utf-8")
    )["breaker"]
    assert breaker["last_pnl"] is None
    assert breaker["last_pnl"] != 0.0
    assert breaker["trip_reason"] == kill_reason
    assert breaker["trip_count"] == 1


def test_kill_process_still_exits_when_the_trip_cannot_be_recorded(
    tmp_path, mock_broker, capsys
) -> None:
    # A risk machine double with no durable trip API must not stop the exit.
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})

    class _NoTripMachine:
        limits = None

        def evaluate(self, metrics):
            from src.guardrails import RiskDecision

            return RiskDecision(
                state=RiskState.KILL_PROCESS,
                previous_state=RiskState.KILL_PROCESS,
                reason="test kill",
                allow_new_entries=False,
                allow_increase_exposure=False,
                allow_reduce_exposure=False,
                force_liquidation=False,
                kill_process=True,
            )

    executor.risk_machine = _NoTripMachine()

    with pytest.raises(SystemExit):
        executor.run_once(now=NOW)

    assert mock_broker.cancel_all_called == 1
    assert "record_breaker_trip" in capsys.readouterr().out


def test_build_risk_metrics_uses_high_watermark_drawdown(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    executor, pm, risk = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    risk.high_watermark_equity = 1000.0
    mock_broker.equity = 940.0

    metrics = executor.build_risk_metrics(pm.snapshot(), [], now=NOW)

    assert metrics.high_watermark_equity == 1000.0
    assert metrics.drawdown == pytest.approx(-0.06)
    # A real 24h window: 940 now vs the 1000 anchor 24h ago.
    assert metrics.rolling_24h_pnl == pytest.approx(-60.0)
    assert metrics.rolling_window_complete is True


def test_build_risk_metrics_reports_unknown_pnl_without_history(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    empty_curve = str(tmp_path / "empty_equity_curve.jsonl")
    executor, pm, _ = _executor(
        tmp_path,
        mock_broker,
        matrix,
        {"AAA": 100.0},
        equity_curve_path=empty_curve,
        prime_telemetry=False,
    )

    metrics = executor.build_risk_metrics(pm.snapshot(), [], now=NOW)

    assert metrics.rolling_24h_pnl is None  # never a silent 0.0
    assert metrics.rolling_window_complete is False
    assert executor._last_rolling_pnl_missing is True


def test_build_risk_metrics_surfaces_stale_data(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    executor, pm, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    executor._allocation = AllocationMatrix(
        as_of=NOW - timedelta(seconds=config.MAX_DATA_STALENESS_SECONDS + 10),
        rows=matrix.rows,
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )

    metrics = executor.build_risk_metrics(pm.snapshot(), [], now=NOW)

    assert metrics.data_staleness_seconds >= config.MAX_DATA_STALENESS_SECONDS


def test_build_risk_metrics_checks_model_registry_and_broker_health(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.broker_available = False
    executor, pm, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    # Mid-run re-verification: the registry can go bad AFTER startup.
    executor.model_registry = _FailingRegistry()

    metrics = executor.build_risk_metrics(pm.snapshot(), [], now=NOW)

    assert metrics.model_artifacts_valid is False
    assert metrics.broker_available is False


def test_run_once_reduces_risk_from_live_drawdown_metrics(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.0)})
    mock_broker.equity = 940.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0)]
    )
    # 24h window: 900 -> 940 is a PROFIT, so the rolling daily-loss breaker
    # cannot fire and this test isolates the drawdown-driven REDUCE_RISK path
    # (-6% from the 1000 high-watermark).
    curve_path = str(tmp_path / "drawdown_curve.jsonl")
    _write_curve(
        curve_path,
        [(NOW - timedelta(hours=config.ROLLING_PNL_WINDOW_HOURS), 900.0)],
    )
    executor, _, risk = _executor(
        tmp_path,
        mock_broker,
        matrix,
        {"AAA": 100.0},
        equity_curve_path=curve_path,
    )
    risk.high_watermark_equity = 1000.0
    executor.portfolio_manager.fifo.add_buy("AAA", 1.0, 100.0)

    submitted = executor.run_once(now=NOW)

    assert submitted and submitted[0].side == "sell"
    assert submitted[0].reduce_only is True
    assert risk.state == RiskState.REDUCE_RISK


# --- frozen-by-default entry gate (SPEC-W1-10: unknown telemetry fails closed)

def test_entry_denied_before_risk_telemetry_is_primed(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(
        tmp_path, mock_broker, matrix, {"AAA": 100.0}, prime_telemetry=False
    )

    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is None  # open-order count is unknown (-1) until metrics run


def test_reduction_allowed_before_risk_telemetry_is_primed(tmp_path, mock_broker) -> None:
    # De-risking is never blocked by unknown telemetry or missing horizons.
    matrix = _alloc({"AAA": _target("AAA", 0.0, horizon_days=1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0)]
    )
    executor, _, _ = _executor(
        tmp_path, mock_broker, matrix, {"AAA": 100.0}, prime_telemetry=False
    )

    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None and intent.side == "sell"


# --- order price telemetry (SPEC-W1-08 I4)

def test_price_telemetry_reports_intraday_close(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})

    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    assert (
        executor.process_symbol(
            symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
        )
        is not None
    )

    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price"] == 100.0
    assert telemetry["price_source"] == "intraday_close"
    assert telemetry["price_age_seconds"] == pytest.approx(0.0)
    assert telemetry["stale"] is False


def test_stale_intraday_price_blocks_entry(tmp_path, mock_broker, capsys) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(
        tmp_path,
        mock_broker,
        matrix,
        {"AAA": 100.0},
        price_age_seconds=config.MAX_DATA_STALENESS_SECONDS + 1.0,
    )

    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is None
    assert "stale_price" in capsys.readouterr().out
    assert executor._last_price_telemetry["AAA"]["stale"] is True


# --- horizon-compatible entry gate (MIN_TRADE_EDGE_BPS / ESTIMATED_ROUND_TRIP_COST_BPS)

def test_entry_blocked_below_required_edge(tmp_path, mock_broker) -> None:
    # 5bps modeled edge < required max(MIN_TRADE_EDGE_BPS, COST_BPS) = 20bps.
    matrix = _alloc({"AAA": _target("AAA", 0.1, expected_return=0.0005)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is None


def test_entry_allowed_when_edge_clears_cost(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1, expected_return=0.01)})  # 100bps
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, pm, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is not None
    assert intent.side == "buy"


def test_entry_fails_closed_without_edge_estimate(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.1, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is None


def test_nan_edge_estimate_fails_closed(tmp_path, mock_broker) -> None:
    import math

    matrix = _alloc({"AAA": _target("AAA", 0.1, expected_return=float("nan"))})
    assert math.isnan(matrix.get("AAA").expected_return)
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    assert (
        executor.process_symbol(
            symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
        )
        is None
    )


def test_reduction_exempt_from_edge_gate(tmp_path, mock_broker) -> None:
    # Held AAA must be reducible even with NO edge estimate on its zero target.
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0)]
    )
    executor, pm, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is True


# --- SPEC-W2-04: limit-order entries + per-decision EdgeBreakdown telemetry


def _entry_intent(tmp_path, mock_broker, *, prices=None, target=None):
    matrix = _alloc({"AAA": target or _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, prices or {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    return executor, intent


def test_entry_intent_is_a_limit_order_with_a_finite_price(tmp_path, mock_broker) -> None:
    import math

    # Out-of-envelope target => urgency 1.0 => MARKETABLE limit, but still a
    # limit that never crosses through the ask.
    executor, intent = _entry_intent(tmp_path, mock_broker)

    assert intent is not None
    assert intent.order_style == "limit"
    assert intent.limit_price is not None
    assert math.isfinite(intent.limit_price) and intent.limit_price > 0.0
    assert 100.0 <= intent.limit_price <= 100.0 * (1.0 + 5.0 / 2.0 / 10_000.0)
    # Decision context is attached for the fill's causal audit trail.
    assert intent.decision_time is not None
    assert intent.decision_time == NOW
    assert intent.reference_price == pytest.approx(100.0)
    assert mock_broker.submitted  # the broker received it


def test_passive_entry_limit_rests_inside_the_mid(tmp_path, mock_broker) -> None:
    # Inside the envelope with a lukewarm timing signal (urgency ~0.51 <
    # URGENCY_MARKETABLE_THRESHOLD): the entry is posted passively below the mid
    # and marked post_only, so it can never cross the book on arrival.
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=0.78, market_value=78.0, avg_entry_price=100.0)]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.order_style == "limit"
    assert intent.limit_price is not None and intent.limit_price < 100.0
    assert intent.post_only is True
    breakdown = executor._last_edge_breakdown["AAA"]  # noqa: SLF001
    assert breakdown.reasons == ("passive_limit",)


def test_edge_breakdown_is_recorded_for_every_decision(tmp_path, mock_broker) -> None:
    executor, intent = _entry_intent(tmp_path, mock_broker)

    assert intent is not None
    breakdown = executor._last_edge_breakdown["AAA"]  # noqa: SLF001
    assert breakdown.allowed is True
    assert breakdown.half_spread_bps == pytest.approx(2.5)  # 5 bps quoted spread
    assert breakdown.slippage_bps_round_trip > 0.0
    assert breakdown.net_edge_bps == pytest.approx(
        breakdown.expected_return_bps - breakdown.all_in_cost_bps
    )
    assert breakdown.limit_price_buy == pytest.approx(intent.limit_price)
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "spread_bps"  # noqa: SLF001


def test_exit_intent_is_a_market_order(tmp_path, mock_broker) -> None:
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0)]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.limit_price is None
    assert intent.post_only is False


def test_fill_log_records_decision_time_reference_and_fill_truth(
    tmp_path, mock_broker
) -> None:
    """SPEC-W2-04: every fill carries decision_time / reference_price /
    fill_time / fill_price so slippage truth and causal ordering are auditable."""
    import pandas as pd

    from src.portfolio_manager import BrokerFill

    executor, intent = _entry_intent(tmp_path, mock_broker)
    assert intent is not None and intent.order_style == "limit"

    pm = executor.portfolio_manager
    client_order_id = mock_broker.submitted[-1][1]
    broker_order_id = f"broker-{client_order_id}"
    # The PM recorded the decision quote/clock under both ids, and persisted it.
    assert pm._order_ref_price[broker_order_id] == pytest.approx(100.0)  # noqa: SLF001
    assert pm._order_decision_time[broker_order_id] == intent.decision_time.isoformat()  # noqa: SLF001

    fill_time = NOW + timedelta(minutes=1)
    fill = BrokerFill(
        fill_id="fill-1",
        order_id=broker_order_id,
        symbol="AAA",
        side="buy",
        filled_qty=float(intent.quantity),
        filled_price=float(intent.limit_price),
        filled_at=fill_time,
        fees=0.0,
        liquidity_flag="limit",
    )
    pm.apply_fill(fill)

    row = pd.read_csv(pm.fills_log_path).iloc[0]
    assert pd.Timestamp(row["decision_time"]) == pd.Timestamp(intent.decision_time)
    assert pd.Timestamp(row["fill_time"]) == pd.Timestamp(fill_time)
    assert pd.Timestamp(row["fill_time"]) > pd.Timestamp(row["decision_time"])
    assert row["reference_price"] == pytest.approx(100.0)
    assert row["fill_price"] == pytest.approx(intent.limit_price)
    assert row["arrival_price"] == pytest.approx(100.0)
    assert pm.causality_violations == 0
