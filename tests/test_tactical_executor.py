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
        bar_volume: float | None = None,
    ) -> None:
        self._prices = prices
        self._price_age_seconds = price_age_seconds
        # ``None`` = the store reports no volume at all (missing indicator).
        self._bar_volume = bar_volume
        # Point-in-time records, keyed like the real store, so the daily-close
        # fallback path can be exercised (`_by_key` is the store's contract).
        self._by_key = {
            (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id): rec
            for rec in (records or [])
        }

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        rows = {}
        for sym in symbols:
            price = self._prices.get(sym, 100.0)
            half_spread = 5.0 / 2.0 / 10_000.0  # a 5 bps book
            rows[sym] = {
                "last_price": price,
                "price_age_seconds": self._price_age_seconds,
                # A REAL book: the executor's hurdle only accepts explicit
                # bid/ask plus the quote's own age (SPEC-W2-04 I3).
                "bid": price * (1.0 - half_spread),
                "ask": price * (1.0 + half_spread),
                "quote_age_seconds": 0.0,
                "spread_bps": 5.0,
                "vwap_distance": 0.0,
                "order_flow_imbalance": 0.0,
                "volume_percentile": 0.5,
            }
        frame = pd.DataFrame.from_dict(rows, orient="index")
        if self._bar_volume is not None:
            # Mirrors the store: an unusable volume is NaN PLUS the 1.0 fill.
            frame["bar_volume"] = float(self._bar_volume)
            frame["bar_volume_missing"] = (
                0.0 if pd.notna(self._bar_volume) else 1.0
            )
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
    bar_volume: float | None = None,
    records: list | None = None,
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
        feature_store=_FakeIntradayStore(
            prices,
            price_age_seconds=price_age_seconds,
            bar_volume=bar_volume,
            records=records,
        ),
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


def _passing_edge(symbol: str, price: float, *, urgency: float = 1.0):
    """A PASSING ``EdgeBreakdown`` for ``symbol`` at a 2 bps book around ``price``.

    SPEC-W2-04 I2: an entry intent has no approved limit price without one, so
    every entry-path test supplies the breakdown the executor would have built.
    """
    from src.edge import evaluate_net_edge

    half = 2.0 / 2.0 / 10_000.0
    return evaluate_net_edge(
        expected_return=0.05,
        horizon_days=1,
        reference_price=price,
        bid=price * (1.0 - half),
        ask=price * (1.0 + half),
        atr_bps=None,
        urgency=urgency,
        symbol=symbol,
        quote_age_seconds=0.0,
    )


def test_convert_weight_delta_hard_caps_notional() -> None:
    class _Snap:
        equity = 1000.0

        def weight(self, symbol):
            return 0.0

    from src.tactical_executor import TacticalSignal

    signal = TacticalSignal(
        symbol="AAA", action="buy", urgency=1.0, confidence=1.0, limit_price=None, reason="x"
    )
    edge = _passing_edge("AAA", 50.0)
    assert edge.allowed is True
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.9,
        snapshot=_Snap(),
        latest_price=50.0,
        signal=signal,
        edge=edge,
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
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "quote"  # noqa: SLF001


def test_bar_volume_caps_the_entry_quantity(tmp_path, mock_broker) -> None:
    """The snapshot's ``bar_volume`` is a REAL participation constraint (I6).

    Desired size: 10% of $1000 = $100, capped by MAX_POSITION_SIZE to $5
    (0.05 shares at $100). A 1-share bar may only absorb
    ``MAX_PARTICIPATION_PCT`` of it, so the order must shrink to 0.02 shares.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(
        tmp_path, mock_broker, matrix, {"AAA": 100.0}, bar_volume=1.0
    )
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    uncapped = config.MAX_POSITION_SIZE / 100.0
    assert intent.quantity == pytest.approx(1.0 * config.MAX_PARTICIPATION_PCT)
    assert intent.quantity < uncapped


def test_missing_bar_volume_does_not_cap_the_entry_quantity(
    tmp_path, mock_broker
) -> None:
    """Wanted liquidity is UNKNOWN, not zero: the cap is skipped, not applied."""
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    from src.guardrails import clamp_position_size

    # (a) No bar_volume column at all -> the store reports no volume history.
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is not None
    # SPEC-W2-04 I2: sized against the LIMIT the entry may pay (this signal is
    # urgent, so the limit is marketable and sits above the reference price),
    # and the (unknown) participation cap did NOT shrink it further.
    assert intent.quantity == pytest.approx(
        clamp_position_size(config.MAX_POSITION_SIZE, intent.limit_price)
    )
    assert intent.quantity * intent.limit_price <= config.MAX_POSITION_SIZE + 1e-9
    assert intent.quantity < config.MAX_POSITION_SIZE / 100.0

    # (b) The store's NaN fill + ``bar_volume_missing = 1.0``: unknown volume is
    # never read as "0 shares traded", which would cap every order to zero.
    executor, _, _ = _executor(
        tmp_path, mock_broker, matrix, {"AAA": 100.0}, bar_volume=float("nan")
    )
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is not None
    assert intent.quantity == pytest.approx(
        clamp_position_size(config.MAX_POSITION_SIZE, intent.limit_price)
    )


def test_zero_bar_volume_absorbs_nothing(tmp_path, mock_broker) -> None:
    """A KNOWN 0-volume bar absorbs nothing: no liquidity, no fill (I6)."""
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(
        tmp_path, mock_broker, matrix, {"AAA": 100.0}, bar_volume=0.0
    )
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    assert (
        executor.process_symbol(
            symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
        )
        is None
    )


def test_forced_liquidation_ignores_a_stale_intraday_price(
    tmp_path, mock_broker, capsys
) -> None:
    """I4: a risk-ordered exit must NOT abort on ``stale_price``.

    The intraday price is two staleness windows old, so every entry-grade path
    refuses it. A forced liquidation still has to leave the position, so it
    falls back to the position's own mark and sells the whole $5 long to 0.0 as
    an ungated reduce-only market order.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=0.05, market_value=5.0, avg_entry_price=100.0)]
    )
    executor, _, _ = _executor(
        tmp_path,
        mock_broker,
        matrix,
        {"AAA": 100.0},
        price_age_seconds=2 * config.MAX_DATA_STALENESS_SECONDS,
    )
    decision = executor.risk_machine.permissions_for_state(RiskState.LIQUIDATE_ONLY)
    assert decision.force_liquidation is True

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.limit_price is None
    assert intent.target_weight_after == pytest.approx(0.0, abs=1e-9)
    assert intent.quantity == pytest.approx(0.05)
    out = capsys.readouterr().out
    assert "stale_price overridden by position_mark" in out
    telemetry = executor._last_price_telemetry["AAA"]  # noqa: SLF001
    # The staleness is overridden for the liquidation, never hidden.
    assert telemetry["stale"] is True
    assert telemetry["liquidation_price_override"] == "position_mark"
    assert telemetry["price"] == pytest.approx(100.0)


def test_stale_price_still_blocks_a_discretionary_exit(tmp_path, mock_broker) -> None:
    """The stale-price override is reserved for ``force_liquidation`` (I4)."""
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=0.05, market_value=5.0, avg_entry_price=100.0)]
    )
    executor, _, _ = _executor(
        tmp_path,
        mock_broker,
        matrix,
        {"AAA": 100.0},
        price_age_seconds=2 * config.MAX_DATA_STALENESS_SECONDS,
    )
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    assert (
        executor.process_symbol(
            symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
        )
        is None
    )
    assert executor._last_price_telemetry["AAA"]["liquidation_price_override"] is None  # noqa: SLF001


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


def test_normalized_fill_keeps_decision_fields_without_an_order_record(
    tmp_path, mock_broker
) -> None:
    """SPEC-W2-04 I1 (0A-8): normalization PRESERVES the decision audit trail.

    ``normalize_broker_fill`` rebuilt every ``BrokerFill`` without
    ``decision_time`` / ``reference_price``, so a fill that never passed through
    ``submit_order_intent`` (a replay fill model, a restart, or an order placed
    outside this manager) lost the very evidence the fills log exists to carry.
    Both the ``BrokerFill`` and the raw-dict spellings must survive end to end --
    including when there is NO prior order record to fall back on.
    """
    import pandas as pd

    from src.portfolio_manager import BrokerFill

    pm = PortfolioManager(
        broker=mock_broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    decision = NOW - timedelta(minutes=5)

    # (1) A BrokerFill carrying the decision context, with no recorded order.
    fill = BrokerFill(
        fill_id="fill-obj",
        order_id="never-submitted",
        symbol="AAA",
        side="buy",
        filled_qty=1.0,
        filled_price=101.0,
        filled_at=NOW,
        fees=0.0,
        liquidity_flag="limit",
        decision_time=decision,
        reference_price=100.0,
    )
    normalized = pm._normalize_fill(fill)  # noqa: SLF001
    assert normalized.decision_time == decision
    assert normalized.reference_price == pytest.approx(100.0)
    pm.apply_fill(normalized)

    # (2) The raw broker/CSV spelling of the same evidence.
    raw = {
        "fill_id": "fill-dict",
        "order_id": "never-submitted-dict",
        "symbol": "AAA",
        "side": "buy",
        "filled_qty": "1.0",
        "filled_price": "101.0",
        "filled_at": NOW.isoformat(),
        "fees": "0.0",
        "decision_time": decision.isoformat(),
        "reference_price": "100.0",
    }
    normalized_dict = pm._normalize_fill(raw)  # noqa: SLF001
    assert normalized_dict.decision_time == decision
    assert normalized_dict.reference_price == pytest.approx(100.0)
    pm.apply_fill(normalized_dict)

    # No order was ever recorded for either fill -- the fallback is what saved it.
    assert pm._order_ref_price == {}  # noqa: SLF001
    assert pm._order_decision_time == {}  # noqa: SLF001
    assert pm.causality_violations == 0

    rows = pd.read_csv(pm.fills_log_path)
    assert list(rows["fill_id"]) == ["fill-obj", "fill-dict"]
    for row in rows.itertuples():
        assert pd.Timestamp(row.decision_time) == pd.Timestamp(decision)
        assert row.reference_price == pytest.approx(100.0)
        assert row.arrival_price == pytest.approx(100.0)
        # 101 vs a 100 reference on a BUY is +100 bps of slippage truth.
        assert row.slippage_bps == pytest.approx(100.0)
        assert pd.Timestamp(row.fill_time) > pd.Timestamp(row.decision_time)


def test_two_full_size_reduce_only_orders_cannot_spend_the_same_position(
    tmp_path,
) -> None:
    """SPEC-W2-04 I1/I4 (0A-8): pending reductions RESERVE the position.

    Each ``reduce_only`` order used to be validated against the unchanged broker
    position alone, so two full-size reductions were both accepted -- and the
    second would have oversold the position, opening a fresh opposite exposure
    while claiming to de-risk.
    """
    from types import SimpleNamespace

    from src.portfolio_manager import BrokerFill

    broker = _TelemetryBroker(equity=1000.0)
    broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=10.0, market_value=1000.0, avg_entry_price=100.0
            )
        ]
    )
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )

    def _intent(quantity: float) -> object:
        return SimpleNamespace(
            symbol="AAA",
            side="sell",
            quantity=quantity,
            order_style="market",
            limit_price=None,
            reduce_only=True,
            target_weight_after=0.0,
            reason="test reduction",
        )

    first = pm.submit_order_intent(_intent(10.0))
    assert first is not None
    assert pm._pending_reduce_qty["AAA"] == pytest.approx(10.0)  # noqa: SLF001

    # Same unchanged position, same full size -> refused, nothing reaches the venue.
    assert pm.submit_order_intent(_intent(10.0)) is None
    # Even a smaller duplicate is refused: the whole position is already reserved.
    assert pm.submit_order_intent(_intent(0.5)) is None
    assert len(broker.submitted) == 1

    # A partial fill spends the reservation, so the REST of the position reopens.
    pm.apply_fill(
        BrokerFill(
            fill_id="fill-1",
            order_id=str(first),
            symbol="AAA",
            side="sell",
            filled_qty=4.0,
            filled_price=100.0,
            filled_at=NOW,
            fees=0.0,
        )
    )
    assert pm._pending_reduce_qty["AAA"] == pytest.approx(6.0)  # noqa: SLF001
    # 4 shares are reducible again; another full-size reduction is still refused.
    assert pm.submit_order_intent(_intent(10.0)) is None
    assert pm.submit_order_intent(_intent(4.0)) is not None

    # Once the broker reports the symbol flat, its reservation is released.
    broker.set_positions([])
    pm._sync_pending_reductions()  # noqa: SLF001
    assert "AAA" not in pm._pending_reduce_qty  # noqa: SLF001


# ---------------------------------------------------------------------------
# Sub-task 0B-12 (SPEC-W2-04 I1/I4, SPEC-W2-05 I1): reduction reservations
# survive an ambiguous submission and a restart, an unrelated fill never
# spends them, and an ambiguous SHORT COVER reserves its cash for the sweep
# ---------------------------------------------------------------------------


class _AmbiguousReduceBroker(_TelemetryBroker):
    """Venue double whose submission times out AFTER a possible acceptance.

    ``PortfolioManager._broker_submit`` catches the raise, marks the submission
    AMBIGUOUS and reports no broker order id -- exactly like a real adapter, and
    exactly what used to leave the reduction un-reserved.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.attempts: list[tuple[str, float, str]] = []

    def submit_order_intent(self, intent, client_order_id):
        self.attempts.append((intent.symbol, intent.quantity, intent.side))
        raise TimeoutError("venue timeout after acceptance")


class _RefusingReduceBroker(_TelemetryBroker):
    """Venue double that CLEANLY refuses (nothing was ever sent)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.attempts: list[tuple[str, float, str]] = []

    def submit_order_intent(self, intent, client_order_id):
        self.attempts.append((intent.symbol, intent.quantity, intent.side))
        return None


def _reduction_manager(broker, tmp_path) -> PortfolioManager:
    """PortfolioManager on tmp-only paths (nothing touches the real CSV logs)."""
    return PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
        trades_log_path=str(tmp_path / "trades.csv"),
    )


def _reduce_intent(side: str, quantity: float) -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        symbol="AAA",
        side=side,
        quantity=quantity,
        order_style="market",
        limit_price=None,
        reduce_only=True,
        target_weight_after=0.0,
        reason="ambiguous reduction",
    )


def test_an_ambiguous_reduction_reserves_shares_across_a_restart(tmp_path) -> None:
    """SPEC-W2-04 I1/I4: no acknowledgement is not a refusal AND not a restart.

    A timed-out ``reduce_only`` sell may be LIVE at the venue, so the shares it
    claims must stay reserved -- including across a process restart. Reserving
    only on a broker id (and persisting nothing) let the next start offer the
    same 10 shares again, and the second full-size sell would flip the position.
    """
    broker = _AmbiguousReduceBroker(equity=1000.0)
    broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=10.0, market_value=1000.0, avg_entry_price=100.0
            )
        ]
    )
    pm = _reduction_manager(broker, tmp_path)

    assert pm.submit_order_intent(_reduce_intent("sell", 10.0)) is None
    assert pm.last_submit_ambiguous() is True
    assert pm._pending_reduce_qty["AAA"] == pytest.approx(10.0)  # noqa: SLF001
    (entry,) = pm._pending_reduce_orders.values()  # noqa: SLF001
    assert entry["symbol"] == "AAA" and entry["side"] == "sell"
    assert entry["qty"] == pytest.approx(10.0)

    # RESTART: a fresh manager on the SAME state path must still hold the shares.
    restarted = _reduction_manager(broker, tmp_path)
    assert restarted._pending_reduce_qty["AAA"] == pytest.approx(10.0)  # noqa: SLF001
    assert restarted._pending_reduce_orders  # noqa: SLF001 -- per-order evidence too

    # ... so a second full-size reduction never reaches the venue.
    assert restarted.submit_order_intent(_reduce_intent("sell", 10.0)) is None
    assert len(broker.attempts) == 1
    assert restarted._pending_reduce_qty["AAA"] == pytest.approx(10.0)  # noqa: SLF001


def test_an_unrelated_buy_fill_never_spends_a_pending_sell_reservation(
    tmp_path,
) -> None:
    """SPEC-W2-04 I1/I4: only the ORDER that reserved the shares may spend them.

    ``_consume_pending_reduction`` used to spend a symbol's reservation on ANY
    fill, so a fresh ``buy`` into a long position released a pending sell's
    shares -- and the next full-size reduction oversold the position precisely
    when it claimed to be de-risking.
    """
    from src.portfolio_manager import BrokerFill

    broker = _AmbiguousReduceBroker(equity=1000.0)
    broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=10.0, market_value=1000.0, avg_entry_price=100.0
            )
        ]
    )
    pm = _reduction_manager(broker, tmp_path)
    assert pm.submit_order_intent(_reduce_intent("sell", 10.0)) is None
    reserved_before = pm._pending_reduce_qty["AAA"]  # noqa: SLF001
    assert reserved_before == pytest.approx(10.0)

    # An UNRELATED buy fill (a new entry, not the reduction) arrives on the long.
    pm.apply_fill(
        BrokerFill(
            fill_id="fill-unrelated-buy",
            order_id="unrelated-buy-order",
            symbol="AAA",
            side="buy",
            filled_qty=2.0,
            filled_price=100.0,
            filled_at=NOW,
            fees=0.0,
        )
    )
    assert pm._pending_reduce_qty["AAA"] == pytest.approx(reserved_before)  # noqa: SLF001

    # The reservation's OWN fill still spends it (4 of 10 shares).
    (order_key,) = pm._pending_reduce_orders  # noqa: SLF001
    pm.apply_fill(
        BrokerFill(
            fill_id="fill-reduction",
            order_id=order_key,
            symbol="AAA",
            side="sell",
            filled_qty=4.0,
            filled_price=100.0,
            filled_at=NOW,
            fees=0.0,
        )
    )
    assert pm._pending_reduce_qty["AAA"] == pytest.approx(6.0)  # noqa: SLF001


def test_an_ambiguous_short_cover_reserves_cash_before_the_sweep(tmp_path) -> None:
    """SPEC-W2-05 I1: a ``reduce_only`` BUY spends cash, so it must reserve too.

    Covering a short is a reduction (the entry gate never sees it), but the
    shares still cost money. An ambiguous cover used to reserve nothing, so the
    SGOV sweep happily rotated the cash a possibly-LIVE buy still needed.
    """
    broker = _AmbiguousReduceBroker(equity=1000.0)
    broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=-5.0, market_value=-500.0, avg_entry_price=100.0
            )
        ]
    )
    pm = _reduction_manager(broker, tmp_path)

    assert pm.submit_order_intent(_reduce_intent("buy", 5.0)) is None
    assert pm.last_submit_ambiguous() is True
    # The shares it covers stay reserved...
    assert pm._pending_reduce_qty["AAA"] == pytest.approx(5.0)  # noqa: SLF001
    # ... AND its cash commitment is visible to the treasury sweep.
    committed = pm.pending_buy_notional_total(
        exclude_symbols=(config.SWEEP_SYMBOL,)
    )
    assert committed > 0.0
    assert {entry["symbol"] for entry in pm._pending_buy_notional.values()} == {  # noqa: SLF001
        "AAA"
    }

    # CONTROL: a clean refusal commits nothing (it never reached the venue).
    clean_broker = _RefusingReduceBroker(equity=1000.0)
    clean_broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=-5.0, market_value=-500.0, avg_entry_price=100.0
            )
        ]
    )
    clean_pm = _reduction_manager(clean_broker, tmp_path / "clean")
    assert clean_pm.submit_order_intent(_reduce_intent("buy", 5.0)) is None
    assert clean_pm.last_submit_ambiguous() is False
    assert clean_pm.pending_buy_notional_total() == 0.0
    assert clean_pm._pending_reduce_qty == {}  # noqa: SLF001


# ---------------------------------------------------------------------------
# Sub-task 0A-5 (I2): a reduction never crosses zero; a flip is an ENTRY
# ---------------------------------------------------------------------------


class _HeldSnap:
    """Snapshot double exposing BOTH the weight and the held position quantity."""

    def __init__(
        self,
        *,
        equity: float = 1_000.0,
        weight: float,
        quantity: float,
        symbol: str = "AAA",
    ) -> None:
        self.equity = equity
        self.positions = {
            symbol: FakeBrokerPosition(
                symbol=symbol,
                qty=quantity,
                market_value=weight * equity,
                avg_entry_price=100.0,
            )
        }

    def weight(self, symbol):
        position = self.positions.get(symbol)
        if position is None or self.equity <= 0:
            return 0.0
        return position.market_value / self.equity


def _flat_signal(symbol: str = "AAA") -> "object":
    from src.tactical_executor import TacticalSignal

    return TacticalSignal(
        symbol=symbol,
        action="sell",
        urgency=1.0,
        confidence=1.0,
        limit_price=None,
        reason="exit",
    )


def test_a_reduction_never_crosses_zero_without_a_passing_edge() -> None:
    """I2: a delta past flat closes the position and STOPS at flat.

    Selling 0.3 of a 0.1 long is a sign flip. Without a passing ``EdgeBreakdown``
    the reversal is not authorized, so the intent must close exactly the held
    quantity (0.1 weight / 0.05 shares) and report ``target_weight_after == 0``
    -- never ``reduce_only`` on an order that opens a short.
    """
    from src.guardrails import clamp_position_size

    snapshot = _HeldSnap(weight=0.10, quantity=0.05)  # $100 notional at $100
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=-0.30,  # 3x the position: would flip it
        snapshot=snapshot,
        latest_price=100.0,
        signal=_flat_signal(),
        edge=None,
    )

    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.limit_price is None
    assert intent.target_weight_after == pytest.approx(0.0, abs=1e-12)
    # Clamped to the flat notional AND capped at the shares actually held.
    assert intent.quantity == pytest.approx(min(clamp_position_size(100.0, 100.0), 0.05))
    assert intent.quantity == pytest.approx(0.05)
    assert intent.quantity * 100.0 <= snapshot.equity * 0.10 + 1e-9


def test_an_authorized_sign_flip_is_a_limit_ENTRY_not_a_reduction() -> None:
    """I2: with a PASSING hurdle the reversal is an exposure-increasing entry.

    The position is deliberately small ($2 short) because one order is hard
    capped at ``MAX_POSITION_SIZE`` ($5): the flip has to be expressible for the
    target weight to land on the other side.
    """
    snapshot = _HeldSnap(weight=-0.002, quantity=-0.02)  # $2 short at $100
    edge = _passing_edge("AAA", 100.0)
    assert edge.allowed is True

    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.30,  # close the short AND open a long
        snapshot=snapshot,
        latest_price=100.0,
        signal=_flat_signal(),
        edge=edge,
    )

    assert intent is not None
    assert intent.side == "buy"
    # NEVER reduce_only: the risk machine would otherwise wave an
    # exposure-INCREASING order through the reduce-only bypass.
    assert intent.reduce_only is False
    assert intent.order_style == "limit"
    assert intent.limit_price is not None and intent.limit_price > 0.0
    assert intent.target_weight_after > 0.0
    assert intent.quantity * intent.limit_price <= config.MAX_POSITION_SIZE + 1e-9


def test_an_entry_is_sized_against_the_limit_price_not_the_reference() -> None:
    """I2: ``quantity * limit_price`` can never exceed ``MAX_POSITION_SIZE``.

    An urgent (marketable) buy limit sits ABOVE the reference price, so sizing
    off the reference let the real order notional exceed the hard cap.
    """
    from src.guardrails import clamp_position_size

    class _Snap:
        equity = 1_000.0

        def weight(self, symbol):
            return 0.0

    edge = _passing_edge("AAA", 100.0, urgency=1.0)
    assert edge.allowed is True
    assert edge.limit_price_buy is not None
    assert edge.limit_price_buy > 100.0  # marketable: above the reference

    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.90,  # $900 desired, capped at $5
        snapshot=_Snap(),
        latest_price=100.0,
        signal=_flat_signal(),
        edge=edge,
    )

    assert intent is not None
    assert intent.quantity == pytest.approx(
        clamp_position_size(config.MAX_POSITION_SIZE, edge.limit_price_buy)
    )
    assert intent.quantity * intent.limit_price <= config.MAX_POSITION_SIZE + 1e-9


def test_portfolio_manager_refuses_a_reduce_only_order_that_opens_exposure(
    tmp_path,
) -> None:
    """I2: ``reduce_only`` must CLOSE the held position -- both checks.

    A reduce-only sell with no long, a reduce-only buy while long, and a
    reduce-only order larger than the position all *increase* exposure while
    claiming to de-risk, so the order intent API must refuse them.
    """
    from types import SimpleNamespace

    broker = _TelemetryBroker(equity=1000.0)
    broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0)]
    )
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )

    def _intent(side: str, quantity: float) -> object:
        return SimpleNamespace(
            symbol="AAA",
            side=side,
            quantity=quantity,
            order_style="market",
            limit_price=None,
            reduce_only=True,
            target_weight_after=0.0,
            reason="test",
        )

    # Buying while long is not a reduction.
    assert pm.submit_order_intent(_intent("buy", 1.0)) is None
    # Selling 2 shares of a 1-share long would open a 1-share short.
    assert pm.submit_order_intent(_intent("sell", 2.0)) is None
    # A reduce-only sell for the FLAT symbol opens a short from nothing.
    flat = _TelemetryBroker(equity=1000.0)
    flat.set_positions([])
    flat_pm = PortfolioManager(
        broker=flat,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate2.json"),
        orders_log_path=str(tmp_path / "orders2.csv"),
        fills_log_path=str(tmp_path / "fills2.csv"),
    )
    assert flat_pm.submit_order_intent(_intent("sell", 1.0)) is None
    assert broker.submitted == [] and flat.submitted == []
    # The legitimate reduction (sell the whole long) still goes through.
    assert pm.submit_order_intent(_intent("sell", 1.0)) is not None
    assert len(broker.submitted) == 1


# ---------------------------------------------------------------------------
# Sub-task 0A-5 (I3): a quote's age is its EVENT time, not its arrival time
# ---------------------------------------------------------------------------


def test_quote_age_uses_the_older_of_event_and_availability_time() -> None:
    """I3: a 30-day-old book is 30 days old even if it just became available.

    ``build_intraday_snapshot`` measured the quote age from ``available_at``
    alone, so a record whose ``event_time`` was a month old but whose
    ``available_at`` was ``as_of`` reported a 0-second-old (i.e. perfectly
    fresh) book -- and the net-edge hurdle happily priced an entry off it.
    """
    from src.data import PointInTimeFeatureStore, PointInTimeRecord

    as_of = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
    stale_event = as_of - timedelta(days=30)
    store = PointInTimeFeatureStore(":mem:")
    records = [
        PointInTimeRecord(
            event_time=stale_event,
            available_at=as_of,
            source="alpaca",
            entity_id="AAA",
            field="bid",
            value=99.99,
            revision_id="bid-1",
        ),
        PointInTimeRecord(
            event_time=stale_event,
            available_at=as_of,
            source="alpaca",
            entity_id="AAA",
            field="ask",
            value=100.01,
            revision_id="ask-1",
        ),
    ]
    store.upsert_records(records)

    features = store.build_intraday_snapshot(
        symbols=["AAA"], as_of=as_of, lookback_minutes=60
    ).frame.loc["AAA"]

    assert features["bid"] == pytest.approx(99.99)
    assert features["ask"] == pytest.approx(100.01)
    assert features["quote_age_seconds"] == pytest.approx(30 * 86_400.0)

    # A FUTURE event stamp is not forgiven by a fresh availability stamp: the
    # most negative age is reported so the hurdle fails closed.
    future = PointInTimeFeatureStore(":mem:")
    future.upsert_records(
        [
            PointInTimeRecord(
                event_time=as_of + timedelta(minutes=5),
                available_at=as_of,
                source="alpaca",
                entity_id="AAA",
                field="bid",
                value=99.99,
                revision_id="bid-2",
            ),
            PointInTimeRecord(
                event_time=as_of,
                available_at=as_of,
                source="alpaca",
                entity_id="AAA",
                field="ask",
                value=100.01,
                revision_id="ask-2",
            ),
        ]
    )
    future_features = future.build_intraday_snapshot(
        symbols=["AAA"], as_of=as_of, lookback_minutes=60
    ).frame.loc["AAA"]
    assert future_features["quote_age_seconds"] < 0.0


# ---------------------------------------------------------------------------
# Sub-task 0A-5 (I4): a forced liquidation must outlive a missing/stale price
# ---------------------------------------------------------------------------


class _MissingRowStore(_FakeIntradayStore):
    """Intraday store with NO row at all for one symbol (the worst snapshot)."""

    def __init__(self, prices, *, missing: str, **kwargs) -> None:
        super().__init__(prices, **kwargs)
        self._missing = missing

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        present = [symbol for symbol in symbols if symbol != self._missing]
        return super().build_intraday_snapshot(
            symbols=present, as_of=as_of, lookback_minutes=lookback_minutes
        )


def test_forced_liquidation_survives_a_missing_intraday_row(
    tmp_path, mock_broker, capsys
) -> None:
    """I4: ``symbol not in frame.index`` must not trap a risk-ordered exit.

    The store has no row at all for AAA, so every entry-grade path refuses. A
    ``force_liquidation`` still has to leave the position, so it prices from the
    position's own mark and sells the whole holding as an ungated reduce-only
    market order -- and the ``price_age=None`` telemetry is formatted safely
    instead of raising a ``TypeError``.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=0.05, market_value=5.0, avg_entry_price=100.0)]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    executor.feature_store = _MissingRowStore({"AAA": 100.0}, missing="AAA")
    decision = executor.risk_machine.permissions_for_state(RiskState.LIQUIDATE_ONLY)
    assert decision.force_liquidation is True

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.quantity == pytest.approx(0.05)
    telemetry = executor._last_price_telemetry["AAA"]  # noqa: SLF001
    assert telemetry["liquidation_price_override"] == "position_mark"
    assert telemetry["price"] == pytest.approx(100.0)
    out = capsys.readouterr().out
    assert "no intraday snapshot row; force_liquidation" in out
    # ``price_age`` is unknown on this path; formatting must not raise.
    assert "price_age_seconds=unknown" in out


def test_a_zero_volume_bar_never_blocks_an_exit(tmp_path, mock_broker) -> None:
    """I4: a reduction is never zeroed by ``bar_volume == 0.0``.

    The participation cap is a LIQUIDITY limit on entries. Applying it to an
    exit made a halted zero-volume bar trap the position in place.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=0.05, market_value=5.0, avg_entry_price=100.0)]
    )
    executor, _, _ = _executor(
        tmp_path, mock_broker, matrix, {"AAA": 100.0}, bar_volume=0.0
    )
    # A forced liquidation is not scaled by timing confidence, so the whole
    # position must be closed -- the only thing that could have stopped it before
    # the fix was the participation cap zeroing the sell to nothing.
    decision = executor.risk_machine.permissions_for_state(RiskState.LIQUIDATE_ONLY)
    assert decision.force_liquidation is True

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is True
    assert intent.quantity == pytest.approx(0.05)


# ---------------------------------------------------------------------------
# Sub-task 0A-5 (I5): an early entry refusal still publishes the breakdown
# ---------------------------------------------------------------------------


def test_missing_snapshot_row_records_and_logs_the_edge_breakdown(
    tmp_path, mock_broker, capsys
) -> None:
    """I5: ``missing_intraday_snapshot`` is a full, auditable entry decision."""
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    executor.feature_store = _MissingRowStore({"AAA": 100.0}, missing="AAA")
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    assert (
        executor.process_symbol(
            symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
        )
        is None
    )

    stored = executor._last_edge_breakdown["AAA"]  # noqa: SLF001
    assert stored.allowed is False
    assert "missing_intraday_snapshot" in stored.reasons
    assert "missing_quote" in stored.reasons
    out = capsys.readouterr().out
    assert "[executor] edge breakdown AAA:" in out
    logged = json.loads(out.rsplit("breakdown_json=", 1)[1].splitlines()[0])
    assert logged["allowed"] is False
    assert "missing_intraday_snapshot" in logged["reasons"]


def test_stale_price_entry_refusal_records_and_logs_the_edge_breakdown(
    tmp_path, mock_broker, capsys
) -> None:
    """I5: a ``stale_price`` entry refusal is not a bare skip line either."""
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(
        tmp_path,
        mock_broker,
        matrix,
        {"AAA": 100.0},
        price_age_seconds=2 * config.MAX_DATA_STALENESS_SECONDS,
    )
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    assert (
        executor.process_symbol(
            symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
        )
        is None
    )

    stored = executor._last_edge_breakdown["AAA"]  # noqa: SLF001
    assert stored.allowed is False
    assert "stale_price" in stored.reasons
    # The market diagnostics are KEPT alongside the refusal reason (both are
    # needed to explain the decision), and the hit is named explicitly.
    assert "stale_quote" in stored.reasons
    out = capsys.readouterr().out
    assert "[executor] edge breakdown AAA:" in out
    logged = json.loads(out.rsplit("breakdown_json=", 1)[1].splitlines()[0])
    assert logged["allowed"] is False
    assert "stale_price" in logged["reasons"]


# ---------------------------------------------------------------------------
# Sub-task 0A-6 (I4/I5): short covering and dust exits bypass the churn gates,
# a short entry is sized against its PASSIVE limit, and reductions log an edge
# ---------------------------------------------------------------------------


def test_forced_liquidation_covers_a_short_during_the_turnover_cooldown(
    tmp_path, mock_broker, capsys
) -> None:
    """I4: covering a short is a REDUCTION -- the dampener must never see it.

    ``current_weight < 0`` with a forced target of 0 produces a POSITIVE delta,
    so the retired ``allowed_delta > _EPS`` test sent the cover into
    ``apply_turnover_dampening`` and the cooldown blocked the liquidation.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=-0.05, market_value=-5.0, avg_entry_price=100.0
            )
        ]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    # An earlier exposure-INCREASING order in this symbol started the cooldown.
    executor._last_increase_ts["AAA"] = NOW  # noqa: SLF001
    decision = executor.risk_machine.permissions_for_state(RiskState.LIQUIDATE_ONLY)
    assert decision.force_liquidation is True

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.side == "buy"
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.limit_price is None
    assert intent.quantity == pytest.approx(0.05)
    assert intent.target_weight_after == pytest.approx(0.0, abs=1e-9)
    out = capsys.readouterr().out
    assert "[executor] edge breakdown AAA:" in out
    assert "breakdown_json=" in out


def test_forced_liquidation_closes_a_dust_short_below_the_minimum_weight(
    tmp_path, mock_broker
) -> None:
    """I4: ``MINIMUM_TRADE_WEIGHT`` is an ENTRY floor, never an exit trap.

    A $0.01 short (a 1e-5 weight) is under the 1e-4 minimum trade weight; a
    risk-ordered liquidation must still close it instead of leaving dust open.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=-0.0001, market_value=-0.01, avg_entry_price=100.0
            )
        ]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    weight = executor.portfolio_manager.snapshot().weight("AAA")
    assert 0.0 < abs(weight) < config.MINIMUM_TRADE_WEIGHT
    decision = executor.risk_machine.permissions_for_state(RiskState.LIQUIDATE_ONLY)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.side == "buy"
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.quantity == pytest.approx(0.0001)
    assert intent.target_weight_after == pytest.approx(0.0, abs=1e-9)


def test_a_short_entry_is_sized_against_its_passive_limit_price() -> None:
    """I4: a passive SHORT limit sits ABOVE the reference price.

    Sizing only long entries against ``max(reference, limit)`` let a short's
    real order notional reach ``quantity * limit_price > MAX_POSITION_SIZE``
    at the venue while looking inside the cap on paper.
    """
    from src.guardrails import clamp_position_size

    class _Snap:
        equity = 1_000.0

        def weight(self, symbol):
            return 0.0

    edge = _passing_edge("AAA", 100.0, urgency=0.2)  # passive sell above mid
    assert edge.allowed is True
    assert edge.limit_price_sell is not None
    assert edge.limit_price_sell > 100.0

    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=-0.90,  # $900 desired short, hard-capped at $5
        snapshot=_Snap(),
        latest_price=100.0,
        signal=_flat_signal(),
        edge=edge,
    )

    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is False
    assert intent.order_style == "limit"
    assert intent.quantity == pytest.approx(
        clamp_position_size(config.MAX_POSITION_SIZE, edge.limit_price_sell)
    )
    assert intent.quantity * intent.limit_price <= config.MAX_POSITION_SIZE + 1e-9
    assert intent.quantity * 100.0 <= config.MAX_POSITION_SIZE + 1e-9


def test_a_reduction_logs_its_edge_breakdown(tmp_path, mock_broker, capsys) -> None:
    """I5: a de-risk is ungated, but it is still an auditable edge decision."""
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0
            )
        ]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.reduce_only is True
    stored = executor._last_edge_breakdown["AAA"]  # noqa: SLF001
    assert stored.allowed is True  # reductions are never gated
    assert "reduce_only" in stored.reasons
    assert stored.order_style == "market"
    out = capsys.readouterr().out
    assert "[executor] edge breakdown AAA:" in out
    logged = json.loads(out.rsplit("breakdown_json=", 1)[1].splitlines()[0])
    assert logged["allowed"] is True
    assert logged["order_style"] == "market"
    assert "reduce_only" in logged["reasons"]


# ---------------------------------------------------------------------------
# Sub-task 0A-7 (I4/I5): a short cover is never blocked by the entry
# settled-cash gate, a 1e-6 dust position stays closable, a refused intent never
# stamps the re-trade cooldown, and a risk-telemetry refusal is a full
# EdgeBreakdown decision
# ---------------------------------------------------------------------------


def test_forced_short_cover_at_zero_settled_cash_reaches_the_broker(
    tmp_path, mock_broker
) -> None:
    """I4 (0A-7): covering a short is a REDUCTION, not an entry.

    ``side == "buy"`` was enough to send a ``reduce_only`` short cover into the
    T+1 settled-cash gate, so with settled cash at 0.00 a risk-ordered
    liquidation never reached the broker. The gate applies to ENTRIES only.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.cash = 0.0  # every settled dollar is already spent
    mock_broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=-0.05, market_value=-5.0, avg_entry_price=100.0
            )
        ]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.LIQUIDATE_ONLY)
    assert decision.force_liquidation is True

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.side == "buy"
    assert intent.reduce_only is True
    assert intent.quantity == pytest.approx(0.05)
    # The cover REACHED the venue: the settled-cash gate never saw it.
    assert len(mock_broker.submitted) == 1
    submitted, _client_id = mock_broker.submitted[0]
    assert submitted.side == "buy"
    assert submitted.reduce_only is True
    assert submitted.quantity == pytest.approx(0.05)


def test_a_dust_short_cover_reaches_the_broker(tmp_path, mock_broker) -> None:
    """I4 (0A-7): ``1e-6`` is the finest lot ``clamp_position_size`` produces.

    The flat test used the 1e-6 reconciliation DUST threshold, so a 1e-6 share
    short looked "flat" and the portfolio manager refused its ``reduce_only``
    cover -- leaving dust the risk machine could never close. Only genuine
    floating-point residue (<= 1e-12) is flat.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.0, expected_return=None)})
    mock_broker.equity = 1000.0
    mock_broker.cash = 0.0
    mock_broker.set_positions(
        [
            FakeBrokerPosition(
                symbol="AAA", qty=-1e-6, market_value=-1e-4, avg_entry_price=100.0
            )
        ]
    )
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.LIQUIDATE_ONLY)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.side == "buy"
    assert intent.reduce_only is True
    assert intent.quantity == pytest.approx(1e-6)
    assert len(mock_broker.submitted) == 1
    submitted, _client_id = mock_broker.submitted[0]
    assert submitted.reduce_only is True
    assert submitted.quantity == pytest.approx(1e-6)
    assert executor.portfolio_manager.current_position_symbols() == {"AAA"}


def test_a_portfolio_manager_refusal_does_not_stamp_the_retrade_cooldown(
    tmp_path, mock_broker
) -> None:
    """I4 (0A-7): only a submitted order may start the cooldown.

    ``process_symbol`` stamped ``_last_increase_ts`` regardless of whether the
    portfolio manager accepted the intent, so a blocked entry (here: settled cash
    at 0.00) penalised the NEXT legitimate attempt for an order that never
    existed -- and reported an intent that never reached the broker.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.cash = 0.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is None
    assert mock_broker.submitted == []
    assert "AAA" not in executor._last_increase_ts


@pytest.mark.parametrize(
    "attribute,value,reason,human",
    [
        ("_last_open_order_count", -1, "open_order_count_unknown",
         "open order count unknown"),
        ("_last_rolling_pnl_missing", True, "rolling_pnl_missing",
         "rolling 24h PnL unknown"),
        ("_last_rolling_window_complete", False, "rolling_window_incomplete",
         "rolling 24h window incomplete"),
    ],
)
def test_risk_telemetry_refusals_log_a_refused_breakdown(
    tmp_path, mock_broker, capsys, attribute, value, reason, human
) -> None:
    """I5 (0A-7): unknown risk telemetry is a DECISION, not a bare skip line.

    The three telemetry refusals ran AFTER the ``allowed=True`` breakdown had
    already been logged, so the audit trail said "allowed" for an entry that was
    then refused -- and ``_last_edge_breakdown`` disagreed with the decision.
    Each refusal must now publish ``allowed=False`` with its own reason.
    """
    matrix = _alloc({"AAA": _target("AAA", 0.1)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    setattr(executor, attribute, value)
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is None
    assert mock_broker.submitted == []
    stored = executor._last_edge_breakdown["AAA"]  # noqa: SLF001
    assert stored.allowed is False
    assert reason in stored.reasons
    out = capsys.readouterr().out
    # The human-readable refusal line is preserved verbatim.
    assert human in out
    assert "[executor] edge breakdown AAA:" in out
    logged = json.loads(out.rsplit("breakdown_json=", 1)[1].splitlines()[0])
    assert logged["allowed"] is False
    assert reason in logged["reasons"]


def test_zero_to_zero_unheld_symbol_returns_none_cleanly_and_held_still_sells(
    tmp_path, mock_broker, capsys
) -> None:
    """SPEC-W7-07l: an unheld 0 -> 0 symbol is a clean no-op.

    It returns None with zero ``reasons=reduce_only`` / ``no passing
    net-edge breakdown`` log spam, while a held position
    (``current_weight > 0``, ``target_weight == 0.0``) still submits its
    ``closing_to_flat`` market sell normally.
    """
    # --- 0 -> 0 unheld: clean no-op ---------------------------------------
    matrix = _alloc({"AAA": _target("AAA", 0.0)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions([])
    executor, _, _ = _executor(tmp_path, mock_broker, matrix, {"AAA": 100.0})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    assert intent is None
    out = capsys.readouterr().out
    assert "reasons=reduce_only" not in out
    assert "no passing net-edge breakdown" not in out

    # --- Held position closing to flat: real market sell ------------------
    held_dir = tmp_path / "held"
    held_dir.mkdir()
    held_matrix = _alloc({"AAA": _target("AAA", 0.0)})
    mock_broker.equity = 1000.0
    mock_broker.set_positions(
        [FakeBrokerPosition(symbol="AAA", qty=1.0, market_value=100.0)]
    )
    executor2, _, _ = _executor(held_dir, mock_broker, held_matrix, {"AAA": 100.0})
    decision2 = executor2.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent2 = executor2.process_symbol(
        symbol="AAA", allocation=held_matrix, risk_decision=decision2, now=NOW
    )
    assert intent2 is not None
    assert intent2.side == "sell"
    assert intent2.reduce_only is True
