"""Dual-horizon event replay (SPEC-W2-06: strictly next-bar fills)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pandas as pd

import config
from backtest import replay_dual_horizon
from src.data import FeatureSnapshot
from src.fifo import FIFOInventory
from src.guardrails import RiskLimits, RiskStateMachine
from src.portfolio_manager import BrokerFill, PortfolioManager
from src.strategist import AllocationMatrix, TargetAllocation
from src.tactical_executor import TacticalExecutor
from tests.conftest import FakeBrokerPosition, MockBroker


class _ReplayBroker(MockBroker):
    """`MockBroker` + honest risk telemetry (unknown telemetry fails closed)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = 0
        self.api_error_rate = 0.0


class _FakeIntradayStore:
    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        half_spread = 4.0 / 2.0 / 10_000.0  # a 4 bps book
        rows = {
            sym: {
                "last_price": 100.0 if sym == "AAA" else 50.0,
                # The store reports bar freshness; replay bars are evaluated
                # as-of the bar itself, so the price is 0s old.
                "price_age_seconds": 0.0,
                # A REAL book + its own age: the entry hurdle accepts nothing
                # less than explicit bid/ask (SPEC-W2-04 I3).
                "bid": (100.0 if sym == "AAA" else 50.0) * (1.0 - half_spread),
                "ask": (100.0 if sym == "AAA" else 50.0) * (1.0 + half_spread),
                "quote_age_seconds": 0.0,
                "spread_bps": 4.0,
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


class _ValidRegistry:
    """In-memory ``ModelRegistry`` double with a callable ``verify()``.

    ``TacticalExecutor`` requires one at construction (SPEC-W1-07): the replay
    harness must prove the same live model-role contract as the live loop.
    """

    def verify(self, required_roles) -> None:
        return None


class _FakeStrategist:
    model_registry = _ValidRegistry()

    def generate_allocation(self, *, as_of):
        rows = {
            "AAA": TargetAllocation(
                symbol="AAA",
                target_weight=0.1,
                min_weight=0.0,
                max_weight=0.15,
                direction_bias="long",
                volatility_ceiling=0.12,
                rebalance_priority=0.1,
                horizon_days=5,
                as_of=as_of,
                expected_return=0.01,  # 100bps over 5 days: clears the 50bps hurdle
            ),
            # HDG is no longer wanted -> target zero so the executor exits it.
            # Exits carry no edge/horizon requirement in spirit: a zero target
            # is a reduction, which is never gated by the horizon contract.
            "HDG": TargetAllocation(
                symbol="HDG",
                target_weight=0.0,
                min_weight=0.0,
                max_weight=0.0,
                direction_bias="flat",
                volatility_ceiling=0.12,
                rebalance_priority=1.0,
                horizon_days=5,
                as_of=as_of,
            ),
        }
        return AllocationMatrix(
            as_of=as_of,
            rows=rows,
            covariance_version="v",
            feature_snapshot_id="s",
            regime="risk_on",
        )


class _PartialFillModel:
    """Fills half the requested quantity to exercise partial-fill handling.

    The interface is the causal one (SPEC-W2-06): the harness only ever calls
    ``fill`` for an intent whose ``decision_time`` is strictly EARLIER than the
    bar being priced, and the fill carries that decision stamp so the fills log
    can be audited.
    """

    def __init__(self) -> None:
        self.calls: list = []

    def fill(self, *, intent, reference_price, now, decision_time=None):
        self.calls.append({"now": now, "decision_time": decision_time})
        return BrokerFill(
            fill_id=str(uuid.uuid4()),
            order_id="",
            symbol=intent.symbol,
            side=intent.side,
            filled_qty=float(intent.quantity) * 0.5,
            filled_price=float(reference_price),
            filled_at=now,
            fees=0.0,
            liquidity_flag=None,
            decision_time=decision_time,
            reference_price=float(reference_price),
        )


def test_dual_horizon_replay_end_to_end(tmp_path) -> None:
    base = datetime(2026, 6, 1, 13, 30, tzinfo=timezone.utc)

    # Broker reports a stale HDG position so the executor sees it as held.
    broker = _ReplayBroker(
        equity=1000.0,
        positions=[FakeBrokerPosition(symbol="HDG", qty=1.0, market_value=50.0, avg_entry_price=50.0)],
    )
    fifo = FIFOInventory()
    fifo.add_buy("HDG", 1.0, 50.0)  # internal inventory matches broker for HDG

    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=fifo,
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    # Full 24h of equity history so the rolling window is COMPLETE at `base`:
    # an incomplete window deliberately denies new entries (SPEC-W1-10).
    curve_path = tmp_path / "equity_curve.jsonl"
    with open(curve_path, "w", encoding="utf-8") as fh:
        for hours_ago in (48, config.ROLLING_PNL_WINDOW_HOURS):
            fh.write(
                json.dumps(
                    {
                        "ts": (base - timedelta(hours=hours_ago)).isoformat(),
                        "equity": 1000.0,
                    }
                )
                + "\n"
            )

    executor = TacticalExecutor(
        strategist=_FakeStrategist(),
        portfolio_manager=pm,
        feature_store=_FakeIntradayStore(),
        risk_machine=risk,
        broker=broker,
        equity_curve_path=str(curve_path),
    )
    # `replay_dual_horizon` drives `process_symbol` directly instead of
    # `run_once`, so it must prime risk telemetry exactly like the live loop
    # (open-order count + rolling 24h PnL); unknown telemetry fails closed.
    executor.build_risk_metrics(pm.snapshot(), [], now=base)

    bars = []
    for i in range(3):
        ts = base.replace(minute=30 + i)
        bars.append({"timestamp": ts, "symbol": "AAA", "close": 100.0})
        bars.append({"timestamp": ts, "symbol": "HDG", "close": 50.0})
    price_panel = pd.DataFrame(bars)

    fill_model = _PartialFillModel()
    fills = replay_dual_horizon(
        price_panel=price_panel,
        feature_store=_FakeIntradayStore(),
        strategist=_FakeStrategist(),
        tactical_executor=executor,
        portfolio_manager=pm,
        slippage_model=fill_model,
    )

    assert not fills.empty
    # AAA was accumulated toward its target via (partial) buy fills.
    assert pm.fifo.open_qty("AAA") > 0.0
    # The orphaned HDG hedge was reduced by at least one sell fill.
    hdg_sells = fills[(fills["symbol"] == "HDG") & (fills["side"] == "sell")]
    assert len(hdg_sells) >= 1
    assert pm.fifo.open_qty("HDG") < 1.0

    # SPEC-W2-06 I1: no fill may share a bar with the decision that produced it.
    fill_times = pd.to_datetime(fills["fill_time"], utc=True)
    decision_times = pd.to_datetime(fills["decision_time"], utc=True)
    assert (fill_times > decision_times).all()
    assert fills["fill_time"].notna().all()
    # The 3-bar panel can only ever fill on bars 1..2: bar 0's decisions have no
    # strictly earlier bar to be priced against.
    assert all(
        pd.Timestamp(call["decision_time"]) < pd.Timestamp(call["now"])
        for call in fill_model.calls
    )
    assert pm.causality_violations == 0


class _RecordingFakeStrategist(_FakeStrategist):
    """`_FakeStrategist` that records the ACTUAL `as_of` of every decision."""

    def __init__(self) -> None:
        self.as_of_calls: list[pd.Timestamp] = []

    def generate_allocation(self, *, as_of):
        self.as_of_calls.append(pd.Timestamp(as_of))
        return super().generate_allocation(as_of=as_of)


def test_multi_day_dual_replay_actual_as_of_is_strictly_before_every_fill(
    tmp_path,
) -> None:
    """SPEC-W2-06 I1 across MULTIPLE trading days.

    The strategist is asked to decide at each day's first bar (its real
    ``as_of``, never a backdated stamp). Every fill must land at a bar strictly
    after that actual as_of, so ``actual_as_of < fill_time`` holds for every
    fill -- not merely ``fill_time > as_of - 1ns``.
    """
    base = datetime(2026, 6, 1, 13, 30, tzinfo=timezone.utc)
    broker = _ReplayBroker(equity=1000.0, positions=[])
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
    curve_path = tmp_path / "equity_curve.jsonl"
    with open(curve_path, "w", encoding="utf-8") as fh:
        for hours_ago in (48, config.ROLLING_PNL_WINDOW_HOURS):
            fh.write(
                json.dumps(
                    {"ts": (base - timedelta(hours=hours_ago)).isoformat(), "equity": 1000.0}
                )
                + "\n"
            )
    strategist = _RecordingFakeStrategist()
    executor = TacticalExecutor(
        strategist=strategist,
        portfolio_manager=pm,
        feature_store=_FakeIntradayStore(),
        risk_machine=risk,
        broker=broker,
        equity_curve_path=str(curve_path),
    )

    # 3 trading days x 2 bars each: a multi-day panel, so a decision taken on
    # day N can only be filled on a later bar (intraday or the next day).
    rows = []
    for day in range(3):
        for slot in range(2):
            stamp = base + timedelta(days=day, minutes=30 * slot)
            rows.append({"timestamp": stamp, "symbol": "AAA", "open": 100.0 + day, "close": 100.5 + day})
    price_panel = pd.DataFrame(rows)
    bar_stamps = set(pd.to_datetime(price_panel["timestamp"], utc=True))
    day_opens = {
        pd.Timestamp(stamp).date(): pd.Timestamp(stamp)
        for stamp in price_panel["timestamp"]
        if stamp == min(
            item for item in price_panel["timestamp"] if pd.Timestamp(item).date() == pd.Timestamp(stamp).date()
        )
    }

    executor.build_risk_metrics(pm.snapshot(), [], now=base)
    fill_model = _PartialFillModel()
    fills = replay_dual_horizon(
        price_panel=price_panel,
        feature_store=_FakeIntradayStore(),
        strategist=strategist,
        tactical_executor=executor,
        portfolio_manager=pm,
        slippage_model=fill_model,
    )

    assert not fills.empty
    assert len(strategist.as_of_calls) == len(day_opens)  # one decision per day
    for as_of in strategist.as_of_calls:
        # The real day-open bar, never a shifted copy of it.
        assert as_of.nanosecond == 0
        assert as_of.tz_convert("UTC") in bar_stamps
        assert as_of.tz_convert("UTC") == day_opens[as_of.date()]

    assert fill_model.calls
    for call in fill_model.calls:
        decision = pd.Timestamp(call["decision_time"])
        fill_time = pd.Timestamp(call["now"])
        # The actual decision as_of in force at that bar is the day open.
        actual_as_of = day_opens[decision.date()]
        assert actual_as_of in strategist.as_of_calls
        assert actual_as_of < fill_time
        assert decision < fill_time
    for _, fill in fills.iterrows():
        assert pd.Timestamp(fill["fill_time"], tz="UTC") > pd.Timestamp(
            fill["decision_time"], tz="UTC"
        )
    assert pm.causality_violations == 0


def test_dual_replay_never_fills_a_decision_on_its_own_bar(tmp_path) -> None:
    """A single-bar panel produces a decision but ZERO fills: no bar is strictly
    after the decision, so the order stays pending (never a same-bar catch-up)."""
    base = datetime(2026, 6, 1, 13, 30, tzinfo=timezone.utc)
    broker = _ReplayBroker(equity=1000.0, positions=[])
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
    curve_path = tmp_path / "equity_curve.jsonl"
    with open(curve_path, "w", encoding="utf-8") as fh:
        for hours_ago in (48, config.ROLLING_PNL_WINDOW_HOURS):
            fh.write(
                json.dumps(
                    {
                        "ts": (base - timedelta(hours=hours_ago)).isoformat(),
                        "equity": 1000.0,
                    }
                )
                + "\n"
            )
    executor = TacticalExecutor(
        strategist=_FakeStrategist(),
        portfolio_manager=pm,
        feature_store=_FakeIntradayStore(),
        risk_machine=risk,
        broker=broker,
        equity_curve_path=str(curve_path),
    )
    executor.build_risk_metrics(pm.snapshot(), [], now=base)

    price_panel = pd.DataFrame([{"timestamp": base, "symbol": "AAA", "close": 100.0}])
    fill_model = _PartialFillModel()
    fills = replay_dual_horizon(
        price_panel=price_panel,
        feature_store=_FakeIntradayStore(),
        strategist=_FakeStrategist(),
        tactical_executor=executor,
        portfolio_manager=pm,
        slippage_model=fill_model,
    )

    assert fills.empty
    assert fill_model.calls == []
    assert pm.fifo.open_qty("AAA") == 0.0
    # The decision itself WAS taken and submitted; it simply never filled.
    assert broker.submitted
