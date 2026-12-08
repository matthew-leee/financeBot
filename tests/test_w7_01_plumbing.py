"""SPEC-W7-01 -- live-blocking plumbing unblocks + ``offensive_micro``.

Offline-only regression suite for all ten deliverables. Every broker/venue is a
deterministic double; no test touches Alpaca/FRED/any network, and every SQLite
artifact lives under ``tmp_path``.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import math
import types
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

import config
import run_bot
from src.broker import Broker, _paper_live_ledger_path
from src.data import (
    PointInTimeFeatureStore,
    PointInTimeRecord,
    persist_live_market_snapshot,
)
from src.edge import evaluate_net_edge
from src.fifo import FIFOInventory
from src.guardrails import (
    DrawdownAction,
    DrawdownLadder,
    RiskLimits,
    RiskMetrics,
    RiskState,
    RiskStateMachine,
    resolve_daily_loss_threshold,
    resolve_position_cap,
    resolve_risk_policy,
)
from src.portfolio_manager import PortfolioManager
from src.strategist import InterdayStrategist, StrategistConfig
from src.tactical_executor import (
    TacticalExecutor,
    _edge_hurdle_bps,
    convert_weight_delta_to_order_intent,
)
from tests.conftest import FakeBrokerPosition, MockBroker

NOW = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)  # 11:00 ET, XNYS open


# ---------------------------------------------------------------------------
# Doubles / helpers
# ---------------------------------------------------------------------------


class _ValidRegistry:
    def verify(self, required_roles) -> None:
        return None


class _Snap:
    def __init__(self, equity: float = 1000.0, weight: float = 0.0) -> None:
        self.equity = equity
        self.positions = {}
        self.internal_weights = {}
        self.gross_exposure = 0.0
        self.net_exposure = 0.0
        self.realized_pnl = 0.0
        self.unrealized_pnl = 0.0
        self._weight = weight

    def weight(self, symbol: str) -> float:
        return self._weight


class _TelemetryBroker(MockBroker):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = 0
        self.api_error_rate = 0.0


class _Store:
    """Intraday snapshot + PIT records double (no network)."""

    def __init__(self, records: list[PointInTimeRecord] | None = None) -> None:
        self._by_key = {
            (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id): rec
            for rec in (records or [])
        }
        self._news: dict = {}

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        half = 5.0 / 2.0 / 10_000.0
        rows = {
            sym: {
                "last_price": 100.0,
                "price_age_seconds": 0.0,
                "bid": 100.0 * (1.0 - half),
                "ask": 100.0 * (1.0 + half),
                "quote_age_seconds": 0.0,
                "spread_bps": 5.0,
                "vwap_distance": 0.0,
                "order_flow_imbalance": 0.0,
                "volume_percentile": 0.5,
            }
            for sym in symbols
        }
        from src.data import FeatureSnapshot

        return FeatureSnapshot(
            frame=pd.DataFrame.from_dict(rows, orient="index"),
            as_of=as_of,
            horizon="intraday",
            lineage={},
        )


def _complete_curve(path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for hours_ago in (48, config.ROLLING_PNL_WINDOW_HOURS):
            fh.write(
                json.dumps(
                    {
                        "ts": (NOW - timedelta(hours=hours_ago)).isoformat(),
                        "equity": 1000.0,
                    }
                )
                + "\n"
            )


def _make_executor(
    tmp_path,
    *,
    broker=None,
    store=None,
    risk_machine=None,
):
    broker = broker or _TelemetryBroker(equity=1000.0)
    curve = str(tmp_path / "equity_curve.jsonl")
    _complete_curve(curve)
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    return TacticalExecutor(
        strategist=None,
        portfolio_manager=pm,
        feature_store=store or _Store(),
        risk_machine=risk_machine
        or RiskStateMachine(
            limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
        ),
        broker=broker,
        model_registry=_ValidRegistry(),
        equity_curve_path=curve,
    )


def _risk_metrics_at(
    *,
    as_of: datetime = NOW,
    equity: float = 2000.0,
    high_watermark: float = 2000.0,
    drawdown: float = 0.0,
    staleness: object = 0,
    rolling_pnl: float = 0.0,
    trailing_7d: float | None = None,
    major_breaks: int = 0,
    api_error_rate: float = 0.0,
    positions_open: bool = False,
) -> RiskMetrics:
    return RiskMetrics(
        as_of=as_of,
        equity=equity,
        high_watermark_equity=high_watermark,
        rolling_24h_pnl=rolling_pnl,
        drawdown=drawdown,
        gross_exposure=0.0,
        net_exposure=0.0,
        largest_symbol_weight=0.0,
        data_staleness_seconds=staleness,  # type: ignore[arg-type]
        major_reconciliation_breaks=major_breaks,
        open_order_count=0,
        api_error_rate=api_error_rate,
        model_artifacts_valid=True,
        broker_available=True,
        positions_open=positions_open,
        trailing_7d_loss_pct=trailing_7d,
    )


def _risk_machine_at(
    tmp_path,
    *,
    limits: RiskLimits | None = None,
    drawdown: float = 0.0,
    staleness: object = 0,
    rolling_pnl: float = 0.0,
    trailing_7d: float | None = None,
    major_breaks: int = 0,
) -> RiskStateMachine:
    machine = RiskStateMachine(
        limits=limits or RiskLimits.from_config(),
        state_path=str(tmp_path / "risk.json"),
    )
    machine.evaluate(
        _risk_metrics_at(
            drawdown=drawdown,
            staleness=staleness,
            rolling_pnl=rolling_pnl,
            trailing_7d=trailing_7d,
            major_breaks=major_breaks,
        )
    )
    return machine


# ---------------------------------------------------------------------------
# Item 1 -- withdrawable cash & scoped ledger path
# ---------------------------------------------------------------------------


def _broker_with_account(payload: object) -> Broker:
    from collections import deque

    broker = Broker.__new__(Broker)
    broker._client = types.SimpleNamespace(
        get_account=lambda: payload,
        get_orders=lambda filter: [],
    )
    # The real deque is created by __init__; recreate the telemetry surface.
    broker._call_log = deque(maxlen=20)
    broker._available = True
    broker._last_call_ts = 0.0
    broker.accounting_ledger = None
    broker._last_open_orders_ok = True
    return broker


def test_paper_margin_cash_without_withdrawable_uses_cash(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "PAPER", True, raising=False)
    broker = _broker_with_account(
        types.SimpleNamespace(cash="1000.00", account_type="margin")
    )

    assert broker.get_withdrawable_cash() == 1000.0


def test_paper_margin_cash_subtracts_ledger_unsettled(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "PAPER", True, raising=False)
    broker = _broker_with_account(
        types.SimpleNamespace(cash="1000.00", account_type="margin")
    )
    broker.accounting_ledger = types.SimpleNamespace(
        unsettled_proceeds=lambda: Decimal("300")
    )

    assert broker.get_withdrawable_cash() == 700.0


def test_paper_margin_falls_back_to_non_marginable_buying_power(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "PAPER", True, raising=False)
    broker = _broker_with_account(
        types.SimpleNamespace(
            equity="1000.00", non_marginable_buying_power="750.00", account_type="margin"
        )
    )

    assert broker.get_withdrawable_cash() == 750.0


def test_missing_cash_and_buying_power_fail_closed(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "PAPER", True, raising=False)
    broker = _broker_with_account(
        types.SimpleNamespace(equity="1000.00", account_type="margin")
    )

    assert broker.get_withdrawable_cash() is None


def test_live_cash_account_keeps_strict_settlement_contract(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "PAPER", False, raising=False)
    broker = _broker_with_account(
        types.SimpleNamespace(cash="1000.00", account_type="cash")
    )
    # Raw cash on a live T+1 cash account is NOT provably settled.
    assert broker.get_withdrawable_cash() is None

    broker._client = types.SimpleNamespace(
        get_account=lambda: types.SimpleNamespace(
            cash="1000.00",
            cash_withdrawable="900.00",
            account_type="cash",
        )
    )
    assert broker.get_withdrawable_cash() == 900.0


def test_unidentifiable_payload_is_not_assumed_paper(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "PAPER", True, raising=False)
    broker = _broker_with_account(types.SimpleNamespace(cash="1000.00", equity="1000"))

    # No account_type / shorting_enabled / account_number and no usable ledger:
    # guessing "paper" is exactly how a live T+1 hold gets spent early.
    assert broker.get_withdrawable_cash() is None


def test_ledger_path_precedence_env_then_namespaced_then_legacy(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    base = tmp_path / "models" / "account_ledger.db"
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(base), raising=False)
    monkeypatch.delattr(config, "ACCOUNTING_DB_PATH", raising=False)
    monkeypatch.delenv("FINANCEBOT_ACCOUNT_LEDGER_PATH", raising=False)
    monkeypatch.delenv("FINANCEBOT_AUTO_INIT_LEDGER", raising=False)
    monkeypatch.setattr(config, "PAPER", True, raising=False)

    broker = _broker_with_account(types.SimpleNamespace(cash="1", account_type="margin"))
    assert broker._resolve_accounting_ledger_path() == str(
        tmp_path / "models" / "account_ledger.paper.db"
    )

    explicit = tmp_path / "explicit.db"
    monkeypatch.setenv("FINANCEBOT_ACCOUNT_LEDGER_PATH", str(explicit))
    assert broker._resolve_accounting_ledger_path() == str(explicit)


def test_auto_init_ledger_creates_paper_schema_not_a_deadlock(
    monkeypatch, tmp_path
) -> None:
    from src.accounting import AccountingLedger

    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    base = tmp_path / "models" / "account_ledger.db"
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(base), raising=False)
    monkeypatch.delattr(config, "ACCOUNTING_DB_PATH", raising=False)
    monkeypatch.setattr(config, "PAPER", True, raising=False)
    monkeypatch.delenv("FINANCEBOT_ACCOUNT_LEDGER_PATH", raising=False)
    monkeypatch.setenv("FINANCEBOT_AUTO_INIT_LEDGER", "true")

    broker = _broker_with_account(types.SimpleNamespace(cash="1", account_type="margin"))
    ledger = broker.get_accounting_ledger()

    assert ledger.path == tmp_path / "models" / "account_ledger.paper.db"
    assert ledger.path.exists()
    assert ledger.scope.mode == "paper"
    assert float(ledger.unsettled_proceeds()) == 0.0
    ledger.close()

    # Without auto-init a DIFFERENT missing ledger still fails closed.
    broker.accounting_ledger = None
    monkeypatch.delenv("FINANCEBOT_AUTO_INIT_LEDGER")
    monkeypatch.setattr(
        config, "ACCOUNT_LEDGER_PATH", str(tmp_path / "other_ledger.db"), raising=False
    )
    with pytest.raises(RuntimeError, match="accounting ledger unavailable"):
        broker.get_accounting_ledger()
    assert isinstance(AccountingLedger, type)


def test_existing_legacy_ledger_still_opens(monkeypatch, tmp_path) -> None:
    from src.accounting import AccountScope, AccountingLedger

    legacy = tmp_path / "legacy_ledger.db"
    ledger = AccountingLedger(
        legacy,
        AccountScope("paper", "legacy"),
        Decimal("100"),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        empty_start_confirmed=True,
    )
    ledger.close()

    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(legacy), raising=False)
    monkeypatch.delattr(config, "ACCOUNTING_DB_PATH", raising=False)
    monkeypatch.delenv("FINANCEBOT_ACCOUNT_LEDGER_PATH", raising=False)
    monkeypatch.delenv("FINANCEBOT_AUTO_INIT_LEDGER", raising=False)
    broker = _broker_with_account(types.SimpleNamespace(cash="1", account_type="margin"))

    opened = broker.get_accounting_ledger()
    assert opened.path == legacy
    opened.close()


# ---------------------------------------------------------------------------
# Item 2 -- open-order pagination (500-order pages)
# ---------------------------------------------------------------------------


class _Order:
    def __init__(self, index: int, submitted_at: datetime) -> None:
        self.id = f"order-{index}"
        self.submitted_at = submitted_at
        self.created_at = submitted_at


class _PagedOrdersClient:
    def __init__(self, total: int, *, ignore_cursor: bool = False) -> None:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.orders = [_Order(i, base + timedelta(seconds=i)) for i in range(total)]
        self.ignore_cursor = ignore_cursor
        self.calls: list[object] = []

    def get_orders(self, filter):  # noqa: A002 - mirrors the SDK call shape
        self.calls.append(filter)
        after = getattr(filter, "after", None)
        limit = int(getattr(filter, "limit", 50) or 50)
        if self.ignore_cursor:
            after = None
        eligible = [o for o in self.orders if after is None or o.submitted_at > after]
        return eligible[:limit]


def _paged_broker(client) -> Broker:
    broker = Broker.__new__(Broker)
    from collections import deque

    broker._client = client
    broker._call_log = deque(maxlen=20)
    broker._available = True
    broker._last_call_ts = 0.0
    broker._last_open_orders_ok = True
    broker.accounting_ledger = None
    return broker


def test_open_order_pagination_returns_all_one_thousand(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    broker = _paged_broker(_PagedOrdersClient(1000))

    orders = broker.list_open_orders()

    assert len(orders) == 1000
    assert len({o.id for o in orders}) == 1000
    assert broker.last_open_orders_ok() is True


def test_full_page_without_advancing_cursor_is_incomplete(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    broker = _paged_broker(_PagedOrdersClient(1000, ignore_cursor=True))

    orders = broker.list_open_orders()

    assert len(orders) == 500
    assert broker.last_open_orders_ok() is False


def test_short_page_stops_without_extra_call(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    client = _PagedOrdersClient(10)
    broker = _paged_broker(client)

    assert len(broker.list_open_orders()) == 10
    assert len(client.calls) == 1


def test_open_order_failure_reports_incomplete(monkeypatch) -> None:
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)

    class _Boom:
        def get_orders(self, filter):
            raise TimeoutError("venue down")

    broker = _paged_broker(_Boom())

    assert broker.list_open_orders() == []
    assert broker.last_open_orders_ok() is False


# ---------------------------------------------------------------------------
# Item 3 -- dual-engine policy wiring, uncapped exits, crypto spot flag
# ---------------------------------------------------------------------------


def test_run_dual_wires_resolved_policy_into_risk_limits() -> None:
    source = inspect.getsource(run_bot.run_dual)
    assert "resolve_risk_policy()" in source
    assert "RiskLimits.from_policy" in source
    assert "universe_size" in source
    assert "verify_promotion_evidence(policy.profile)" in source


def test_entry_sizing_uses_the_resolved_policy_cap() -> None:
    from src.tactical_executor import TacticalSignal

    edge = evaluate_net_edge(
        expected_return=0.05,
        horizon_days=1,
        reference_price=100.0,
        bid=99.99,
        ask=100.01,
        quote_age_seconds=0.0,
        symbol="AAA",
        atr_bps=None,
        urgency=0.2,
    )
    signal = TacticalSignal(
        symbol="AAA", action="buy", urgency=0.2, confidence=1.0,
        limit_price=None, reason="test",
    )
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.25,
        snapshot=_Snap(equity=1000.0),
        latest_price=100.0,
        signal=signal,
        edge=edge,
        max_position_notional=250.0,
    )

    assert intent is not None
    assert intent.quantity == pytest.approx(2.5)  # $250, not the legacy $5
    assert intent.quantity * intent.limit_price <= 250.0 + 1e-9


def test_reduce_only_exit_is_never_clamped_by_the_order_cap() -> None:
    from src.tactical_executor import TacticalSignal

    signal = TacticalSignal(
        symbol="AAA", action="sell", urgency=1.0, confidence=1.0,
        limit_price=None, reason="exit",
    )
    # A $500 position under a $5 legacy cap: the exit must still sell ALL 5.0
    # shares, not 0.05.
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=-0.5,
        snapshot=_Snap(equity=1000.0, weight=0.5),
        latest_price=100.0,
        signal=signal,
        edge=None,
    )

    assert intent is not None
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.quantity == pytest.approx(5.0)
    assert intent.target_weight_after == pytest.approx(0.0)


def test_crypto_spot_entry_blocked_when_disabled(monkeypatch, tmp_path) -> None:
    from tests.test_horizon_edge_gate import _alloc, _target

    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False, raising=False)
    matrix = _alloc(
        {"BTC/USD": _target("BTC/USD", target_weight=0.10, expected_return=0.05)}
    )
    executor = _make_executor(tmp_path)
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    assert (
        executor.process_symbol(
            symbol="BTC/USD", allocation=matrix, risk_decision=decision, now=NOW
        )
        is None
    )


def test_crypto_reduce_only_sell_allowed_when_disabled(monkeypatch, tmp_path) -> None:
    from tests.test_horizon_edge_gate import _alloc, _target

    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False, raising=False)
    broker = _TelemetryBroker(
        equity=1000.0,
        positions=[
            FakeBrokerPosition(
                symbol="BTC/USD", qty=0.05, market_value=5.0, avg_entry_price=100.0
            )
        ],
    )
    matrix = _alloc(
        {"BTC/USD": _target("BTC/USD", target_weight=0.0, expected_return=None)}
    )
    executor = _make_executor(tmp_path, broker=broker)
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)

    intent = executor.process_symbol(
        symbol="BTC/USD", allocation=matrix, risk_decision=decision, now=NOW
    )

    assert intent is not None
    assert intent.reduce_only is True
    assert intent.side == "sell"


# ---------------------------------------------------------------------------
# Item 4 -- XNYS hours, per-class staleness, stale -> FREEZE_NEW_ENTRIES
# ---------------------------------------------------------------------------


def _pit(source: str, entity: str, at: datetime) -> PointInTimeRecord:
    return PointInTimeRecord(
        event_time=at,
        available_at=at,
        source=source,
        entity_id=entity,
        field="close",
        value=1.0,
        revision_id=f"{source}:{entity}:{at.isoformat()}",
    )


def test_weekend_equity_close_is_anchored_to_prior_session(tmp_path) -> None:
    sunday = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
    friday_close = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)
    executor = _make_executor(
        tmp_path, store=_Store([_pit("alpaca", "AAA", friday_close)])
    )

    assert executor._data_staleness_seconds(_Snap(), sunday) == 0


def test_fresh_crypto_or_fred_cannot_mask_stale_equities(tmp_path) -> None:
    sunday = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    stale_equity = datetime(2026, 12, 3, 21, 0, tzinfo=timezone.utc)  # Thursday
    fresh_fred = datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc)
    fresh_crypto = datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)
    executor = _make_executor(
        tmp_path,
        store=_Store(
            [
                _pit("alpaca", "AAA", stale_equity),
                _pit("fred", "CPI", fresh_fred),
                _pit("alpaca", "BTC/USD", fresh_crypto),
            ]
        ),
    )

    staleness = executor._data_staleness_seconds(_Snap(), sunday)

    # Anchored to Friday's close, Thursday's equity close is still ~24h old.
    assert staleness >= 23 * 3600


def test_crypto_only_store_has_no_equity_evidence(tmp_path) -> None:
    sunday = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
    executor = _make_executor(
        tmp_path, store=_Store([_pit("alpaca", "BTC/USD", sunday)])
    )

    assert (
        executor._data_staleness_seconds(_Snap(), sunday)
        >= int(config.MAX_DATA_STALENESS_SECONDS) + 1
    )


def test_critically_stale_data_freezes_entries_never_liquidates(tmp_path) -> None:
    machine = _risk_machine_at(
        tmp_path, staleness=int(config.MAX_DATA_STALENESS_SECONDS) * 4
    )

    assert machine.state is RiskState.FREEZE_NEW_ENTRIES
    assert machine.state is not RiskState.LIQUIDATE_ONLY


def test_unknown_staleness_freezes_entries(tmp_path) -> None:
    machine = _risk_machine_at(tmp_path, staleness=None)

    assert machine.state is RiskState.FREEZE_NEW_ENTRIES


# -- reviewer B1: staleness is equity-anchored -------------------------------


def _executor_with_fresh_equity(tmp_path, store):
    executor = _make_executor(tmp_path, store=store)
    return executor


def test_two_hour_old_allocation_does_not_freeze_fresh_equity(tmp_path) -> None:
    executor = _executor_with_fresh_equity(
        tmp_path, _Store([_pit("alpaca", "AAA", NOW - timedelta(minutes=2))])
    )
    executor._allocation = types.SimpleNamespace(as_of=NOW - timedelta(hours=2))

    metrics = executor.build_risk_metrics(_Snap(), [], now=NOW)
    decision = executor.risk_machine.evaluate(metrics)

    assert metrics.data_staleness_seconds == pytest.approx(120)
    assert metrics.data_staleness_seconds < 3 * config.MAX_DATA_STALENESS_SECONDS
    assert decision.state is RiskState.NORMAL


def test_two_day_old_fred_record_does_not_freeze_fresh_equity(tmp_path) -> None:
    executor = _executor_with_fresh_equity(
        tmp_path,
        _Store(
            [
                _pit("alpaca", "AAA", NOW - timedelta(minutes=2)),
                _pit("fred", "CPI", NOW - timedelta(days=2)),
            ]
        ),
    )

    metrics = executor.build_risk_metrics(_Snap(), [], now=NOW)
    decision = executor.risk_machine.evaluate(metrics)

    assert metrics.data_staleness_seconds == pytest.approx(120)
    assert decision.state is RiskState.NORMAL


def test_fresh_crypto_cannot_mask_a_one_hour_stale_equity(monkeypatch, tmp_path) -> None:
    # Reviewer B1: when spot crypto IS armed, its bar age joins the max but
    # still cannot rescue a stale equity book.
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", True, raising=False)
    executor = _executor_with_fresh_equity(
        tmp_path,
        _Store(
            [
                _pit("alpaca", "AAA", NOW - timedelta(hours=1)),
                _pit("alpaca", "BTC/USD", NOW - timedelta(seconds=10)),
                _pit("fred", "CPI", NOW - timedelta(seconds=10)),
            ]
        ),
    )

    metrics = executor.build_risk_metrics(_Snap(), [], now=NOW)

    assert metrics.data_staleness_seconds == pytest.approx(3600)
    assert metrics.data_staleness_seconds > 3 * config.MAX_DATA_STALENESS_SECONDS


# -- reviewer B2: unknown staleness must not mask LIQUIDATE_ONLY -------------


@pytest.mark.parametrize("staleness", [float("nan"), float("inf"), None])
def test_unknown_staleness_never_masks_a_reconciliation_break(
    tmp_path, staleness
) -> None:
    machine = _risk_machine_at(
        tmp_path, staleness=staleness, major_breaks=1
    )

    assert machine.state is RiskState.LIQUIDATE_ONLY


@pytest.mark.parametrize("staleness", [float("nan"), float("inf")])
def test_unknown_staleness_never_masks_legacy_liquidate_drawdown(
    tmp_path, staleness
) -> None:
    machine = _risk_machine_at(
        tmp_path,
        staleness=staleness,
        drawdown=config.RISK_LIQUIDATE_DRAWDOWN - 0.001,
    )

    assert machine.state is RiskState.LIQUIDATE_ONLY


def test_unknown_staleness_alone_still_freezes_never_normal(tmp_path) -> None:
    machine = _risk_machine_at(tmp_path, staleness=float("nan"))

    assert machine.state is RiskState.FREEZE_NEW_ENTRIES


def test_equity_market_open_never_returns_none_and_uses_broker_clock(
    monkeypatch, tmp_path
) -> None:
    class _ClosedBroker(_TelemetryBroker):
        def get_equity_market_open(self):
            return False

    executor = _make_executor(tmp_path, broker=_ClosedBroker(equity=1000.0))
    assert executor._equity_market_open(NOW) is False

    class _UnreadableBroker(_TelemetryBroker):
        def get_equity_market_open(self):
            return None

    calendar_executor = _make_executor(
        tmp_path, broker=_UnreadableBroker(equity=1000.0)
    )
    assert calendar_executor._equity_market_open(NOW) is True  # XNYS 11:00 ET


def test_xnys_holiday_and_half_day_are_not_regular_sessions(tmp_path) -> None:
    executor = _make_executor(tmp_path)

    # 2026-07-04 falls on Saturday; NYSE observes the holiday on Friday 3 July.
    assert (
        executor._equity_market_open(
            datetime(2026, 7, 3, 15, 0, tzinfo=timezone.utc)
        )
        is False
    )
    # 2026-07-02 is a scheduled 13:00 ET early close: 13:30 ET is closed.
    assert (
        executor._equity_market_open(
            datetime(2026, 7, 2, 17, 30, tzinfo=timezone.utc)
        )
        is False
    )
    # ...while 12:00 ET on the same half-day is still a regular session.
    assert (
        executor._equity_market_open(
            datetime(2026, 7, 2, 16, 0, tzinfo=timezone.utc)
        )
        is True
    )


def test_sweep_receives_a_real_market_open_verdict(monkeypatch, tmp_path) -> None:
    import src.tactical_executor as tactical_executor

    captured: dict = {}

    def _fake_execute(**kwargs):
        captured.update(kwargs)
        return types.SimpleNamespace(plan=object(), submitted=False, intent=None)

    monkeypatch.setattr(
        tactical_executor, "execute_sweep_after_entries", _fake_execute
    )
    executor = _make_executor(tmp_path)

    executor._sweep_idle_cash(
        now=NOW, snapshot=_Snap(), entries=[], prior_pending_notional=0.0
    )

    assert isinstance(captured.get("market_open"), bool)
    assert captured["market_open"] is True


# ---------------------------------------------------------------------------
# Item 5 -- covariance annualization
# ---------------------------------------------------------------------------


def _strategist(**overrides) -> InterdayStrategist:
    base = dict(
        core_universe=("AAA", "BBB"),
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
    )
    base.update(overrides)
    return InterdayStrategist(
        config=StrategistConfig(**base), feature_store=object(), model_registry=None
    )


def test_one_percent_daily_vol_annualizes_to_about_15_87_pct() -> None:
    strat = _strategist()
    idx = pd.date_range("2025-01-01", periods=1000, freq="D", tz="UTC")
    values = np.array([0.01 if i % 2 == 0 else -0.01 for i in range(1000)])
    returns = pd.DataFrame({"AAA": values}, index=idx)

    cov = strat.estimate_covariance(returns, halflife_days=63, shrinkage=0.0)
    annual_vol = math.sqrt(float(cov.loc["AAA", "AAA"]))

    assert annual_vol == pytest.approx(0.01 * math.sqrt(252.0), rel=1e-3)
    assert annual_vol == pytest.approx(0.1587, abs=2e-3)


def test_annualization_scales_daily_covariance_exactly_once() -> None:
    strat = _strategist()
    rng = np.random.default_rng(7)
    idx = pd.date_range("2025-01-01", periods=200, freq="D", tz="UTC")
    returns = pd.DataFrame({"AAA": rng.normal(0, 0.01, 200)}, index=idx)

    daily = strat.estimate_covariance(
        returns, halflife_days=63, shrinkage=0.0, annualization_factor=1.0
    )
    annual = strat.estimate_covariance(
        returns, halflife_days=63, shrinkage=0.0, annualization_factor=252.0
    )

    assert float(annual.loc["AAA", "AAA"]) == pytest.approx(
        float(daily.loc["AAA", "AAA"]) * 252.0, rel=1e-12
    )
    with pytest.raises(ValueError):
        strat.estimate_covariance(
            returns, halflife_days=63, shrinkage=0.0, annualization_factor=0.0
        )


def test_target_allocation_reports_annualized_expected_volatility() -> None:
    strat = _strategist()
    covariance = pd.DataFrame(
        [[0.0252]], index=["AAA"], columns=["AAA"]
    )  # 15.87% annualized
    rows = strat.build_target_rows(
        pd.Series({"AAA": 0.1}),
        pd.Series({"AAA": 0.01}),
        covariance,
        "risk_on",
        pd.Series(dtype="float64"),
        as_of=NOW,
    )

    assert rows["AAA"].expected_volatility == pytest.approx(math.sqrt(0.0252))
    assert rows["AAA"].expected_volatility > 0.15


# ---------------------------------------------------------------------------
# Item 6 -- exposure caps, hedge gate, equity-only regime
# ---------------------------------------------------------------------------


def test_long_only_net_cap_scales_proportionally_and_stays_non_negative() -> None:
    strat = _strategist(allow_core_shorts=False, max_net_exposure=0.6)
    weights = pd.Series({"AAA": 0.5, "BBB": 0.4}, dtype="float64")

    capped = strat._apply_exposure_caps(weights)

    assert capped.sum() == pytest.approx(0.6)
    assert capped.min() >= 0.0
    assert (capped > 0.0).all()


def test_signed_book_keeps_uniform_net_shift() -> None:
    strat = _strategist(allow_core_shorts=True, max_net_exposure=0.1)
    weights = pd.Series({"AAA": 0.5, "BBB": -0.1}, dtype="float64")

    capped = strat._apply_exposure_caps(weights)

    assert abs(capped.sum()) <= 0.1 + 1e-12


def test_hedge_overlay_disabled_emits_zero_hedges(monkeypatch) -> None:
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    strat = _strategist()
    cov = pd.DataFrame(
        [[0.04, -0.03], [-0.03, 0.04]], index=["AAA", "HDG"], columns=["AAA", "HDG"]
    )

    overlay = strat.compute_portfolio_hedge_overlay(
        core_weights=pd.Series({"AAA": 0.2}), covariance=cov
    )

    assert float(overlay["HDG"]) == 0.0


def test_crypto_volatility_is_excluded_from_equity_regime() -> None:
    strat = _strategist()
    features = pd.DataFrame(
        {
            "vol_63": [0.10, 0.95],
            "drawdown_252": [-0.02, -0.60],
        },
        index=["AAA", "BTC/USD"],
    )

    assert strat._classify_regime(features) == "risk_on"

    equity_crisis = pd.DataFrame(
        {
            "vol_63": [0.10, 0.05],
            "drawdown_252": [-0.30, 0.0],
        },
        index=["AAA", "BTC/USD"],
    )
    assert strat._classify_regime(equity_crisis) == "crisis"


# ---------------------------------------------------------------------------
# Item 7 -- once-per-trade net-edge hurdle
# ---------------------------------------------------------------------------


def _edge(expected_return: float, horizon_days: int | None) -> object:
    return evaluate_net_edge(
        expected_return=expected_return,
        horizon_days=horizon_days,
        reference_price=100.0,
        bid=99.99,
        ask=100.01,
        quote_age_seconds=0.0,
        symbol="AAA",
        atr_bps=None,
        urgency=0.2,
    )


def test_ten_day_120bps_trade_clears_once_per_trade_hurdle() -> None:
    breakdown = _edge(0.0120, 10)

    assert breakdown.allowed is True
    # 11 bps all-in + max(15, 1.5*10=15) = 26 bps required.
    assert breakdown.expected_return_bps == pytest.approx(120.0)
    assert breakdown.net_edge_bps == pytest.approx(109.0)


def test_ten_day_20bps_trade_is_below_the_hurdle() -> None:
    breakdown = _edge(0.0020, 10)

    assert breakdown.allowed is False
    assert "below_min_edge" in breakdown.reasons


def test_thirty_day_boundary_is_cost_plus_opportunity_carry() -> None:
    # all_in 11 + carry 1.5*30 = 56 bps.
    assert _edge(0.0055, 30).allowed is False
    assert _edge(0.0056, 30).allowed is True
    assert _edge_hurdle_bps(30) == pytest.approx(
        config.ESTIMATED_ROUND_TRIP_COST_BPS
        + config.OPPORTUNITY_CARRY_BPS_DAY * 30
    )


def test_exit_is_ungated_and_missing_horizon_still_fails_closed() -> None:
    exit_breakdown = evaluate_net_edge(
        expected_return=None,
        horizon_days=None,
        reference_price=100.0,
        bid=99.99,
        ask=100.01,
        quote_age_seconds=0.0,
        symbol="AAA",
        atr_bps=None,
        urgency=1.0,
        reduce_only=True,
    )
    assert exit_breakdown.allowed is True
    assert "reduce_only" in exit_breakdown.reasons

    entry = _edge(0.10, None)
    assert entry.allowed is False
    assert "invalid_horizon" in entry.reasons


# ---------------------------------------------------------------------------
# Item 8 -- multi-process safe PIT persistence
# ---------------------------------------------------------------------------


def _write_record(path: str, index: int) -> int:
    store = PointInTimeFeatureStore(path)
    store.upsert_records(
        [
            PointInTimeRecord(
                event_time=NOW,
                available_at=NOW,
                source="alpaca",
                entity_id=f"SYM{index}",
                field="close",
                value=float(index),
                revision_id=f"r{index}",
            )
        ]
    )
    return store.save_to_disk()


def test_concurrent_flock_writers_lose_zero_records(tmp_path) -> None:
    from multiprocessing import get_context

    ctx = get_context("fork")
    queue = ctx.Queue()
    processes = [
        ctx.Process(target=_write_record, args=(str(tmp_path), i)) for i in range(4)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0

    store = PointInTimeFeatureStore(str(tmp_path))
    assert store.load_from_disk() == 4
    assert sorted(rec.entity_id for rec in store._by_key.values()) == [
        "SYM0",
        "SYM1",
        "SYM2",
        "SYM3",
    ]


def test_reload_merge_preserves_another_process_record(tmp_path) -> None:
    first = PointInTimeFeatureStore(str(tmp_path))
    first.upsert_records([_pit("alpaca", "AAA", NOW)])
    assert first.save_to_disk() == 1

    # A second process loaded BEFORE the first write and now writes its own
    # record: the merge must keep both, not replace the file with one row.
    second = PointInTimeFeatureStore(str(tmp_path))
    second.upsert_records([_pit("alpaca", "BBB", NOW)])
    assert second.save_to_disk() == 2

    third = PointInTimeFeatureStore(str(tmp_path))
    assert third.load_from_disk() == 2
    assert {rec.entity_id for rec in third._by_key.values()} == {"AAA", "BBB"}


def test_live_market_snapshot_is_written_atomically(tmp_path) -> None:
    target = tmp_path / "models" / "live_market_snapshot.json"

    written = persist_live_market_snapshot(
        {"AAPL": {"bid": 99.99, "ask": 100.01}}, path=str(target)
    )

    assert written == str(target)
    assert json.loads(target.read_text(encoding="utf-8"))["AAPL"]["bid"] == 99.99


# ---------------------------------------------------------------------------
# Item 9 -- historical FRED available_at vintage fix
# ---------------------------------------------------------------------------


def _fred_backfill_records(*, backfill_mode: bool, retrieved_at: datetime):
    from src.macro import FredConnector

    series = "W7TST"
    config.FRED_SERIES[series] = ("W7TST", "value", 30.0)
    try:
        connector = FredConnector(
            http_get=lambda **kwargs: b"DATE,W7TST\n2025-01-01,1.5\n",
            sleeper=lambda seconds: None,
            delay_seconds=0,
            retrieved_at=retrieved_at,
            backfill_mode=backfill_mode,
        )
        records = connector.fetch_series(
            series_ids=(series,),
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2026, 12, 31, tzinfo=timezone.utc),
        )
    finally:
        config.FRED_SERIES.pop(series, None)
    return records


def test_fred_backfill_uses_publication_date_but_keeps_retrieved_at() -> None:
    event = datetime(2025, 1, 1, tzinfo=timezone.utc)
    retrieved = datetime(2026, 12, 1, tzinfo=timezone.utc)

    records = _fred_backfill_records(backfill_mode=True, retrieved_at=retrieved)

    assert records[0].available_at == event + timedelta(days=30)
    assert records[0].retrieved_at == retrieved
    assert records[0].available_at < retrieved


def test_fred_realtime_default_still_stamps_retrieval() -> None:
    event = datetime(2025, 1, 1, tzinfo=timezone.utc)
    retrieved = event + timedelta(days=100)

    records = _fred_backfill_records(backfill_mode=False, retrieved_at=retrieved)

    assert records[0].available_at == retrieved
    assert records[0].available_at >= event + timedelta(days=30)


def test_fred_backfill_never_moves_available_at_before_the_lag() -> None:
    event = datetime(2025, 1, 1, tzinfo=timezone.utc)
    records = _fred_backfill_records(
        backfill_mode=True, retrieved_at=event + timedelta(days=1)
    )

    assert records[0].available_at == event + timedelta(days=30)


# ---------------------------------------------------------------------------
# Item 10 -- offensive_micro profile + drawdown ladder
# ---------------------------------------------------------------------------


@pytest.fixture
def offensive_policy(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "offensive_micro")
    for name in (
        "FINANCEBOT_MAX_POSITION_PCT",
        "FINANCEBOT_MAX_POSITION_SIZE_ABS",
        "FINANCEBOT_MAX_GROSS_EXPOSURE_PCT",
        "FINANCEBOT_DAILY_LOSS_LIMIT_PCT",
        "FINANCEBOT_DAILY_LOSS_LIMIT_ABS",
        "FINANCEBOT_MAX_OPEN_POSITIONS",
    ):
        monkeypatch.delenv(name, raising=False)
    return resolve_risk_policy(
        risk_state_path=str(tmp_path / "risk.json"),
        clear_path=str(tmp_path / "clear.json"),
    )


def test_offensive_micro_profile_caps(offensive_policy) -> None:
    policy = offensive_policy
    assert policy.profile == "offensive_micro"
    assert policy.max_position_pct == 0.25
    assert policy.max_position_size_abs == 1250.00
    assert policy.max_gross_exposure_pct == 1.00
    assert policy.daily_loss_pct == 0.06
    assert policy.daily_loss_limit_abs == 600.00
    assert policy.max_open_positions == 6
    assert policy.drawdown_ladder is not None

    assert resolve_position_cap(policy, 1000.0) == pytest.approx(250.0)
    assert resolve_position_cap(policy, 5000.0) == pytest.approx(1250.0)
    assert resolve_position_cap(policy, 100_000.0) == pytest.approx(1250.0)
    assert resolve_daily_loss_threshold(policy, 1000.0) == pytest.approx(-60.0)
    assert resolve_daily_loss_threshold(policy, 20_000.0) == pytest.approx(-600.0)


def test_offensive_micro_owner_overrides_honored_except_daily_loss_ceiling(
    monkeypatch, offensive_policy
) -> None:
    # SPEC-W7-07b: valid owner /etc/financebot.env overrides are honored
    # directly on normal startup; only the -6% daily-loss ceiling still
    # clamps (never loosened past -6%).
    monkeypatch.setenv("FINANCEBOT_MAX_POSITION_PCT", "0.99")
    monkeypatch.setenv("FINANCEBOT_MAX_POSITION_SIZE_ABS", "99999")
    monkeypatch.setenv("FINANCEBOT_MAX_GROSS_EXPOSURE_PCT", "1.0")
    monkeypatch.setenv("FINANCEBOT_DAILY_LOSS_LIMIT_PCT", "0.99")
    monkeypatch.setenv("FINANCEBOT_DAILY_LOSS_LIMIT_ABS", "99999")
    monkeypatch.setenv("FINANCEBOT_MAX_OPEN_POSITIONS", "99")
    import tempfile

    policy = resolve_risk_policy(
        risk_state_path=tempfile.mktemp(), clear_path=tempfile.mktemp()
    )

    assert policy.max_position_pct == 0.99
    assert policy.max_position_size_abs == 99999.00
    assert policy.max_gross_exposure_pct == 1.00
    assert policy.daily_loss_pct == 0.06  # hard -6% ceiling
    assert policy.daily_loss_limit_abs == 99999.00
    assert policy.max_open_positions == 99


def test_policy_is_frozen_against_ai_or_caller_escalation(offensive_policy) -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        offensive_policy.max_position_size_abs = 1_000_000  # type: ignore[misc]


def test_drawdown_ladder_actions() -> None:
    ladder = DrawdownLadder()

    assert ladder.action(drawdown=-0.09) is DrawdownAction.NONE
    assert ladder.action(drawdown=-0.10) is DrawdownAction.HALF_KELLY
    assert (
        ladder.action(drawdown=-0.05, trailing_7d_loss_pct=-0.12)
        is DrawdownAction.FREEZE_NEW_ENTRIES
    )
    assert ladder.action(drawdown=-0.18) is DrawdownAction.DIRECTIONAL_CUT
    assert ladder.action(drawdown=-0.25) is DrawdownAction.KILL_PROCESS
    assert ladder.sleeve_demote_drawdown == -0.30
    assert ladder.edge_hurdle_multiplier == 1.5
    assert ladder.kelly_multiplier == 0.5


def test_risk_machine_enforces_offensive_ladder(offensive_policy, tmp_path) -> None:
    limits = RiskLimits.from_policy(offensive_policy, equity=2000.0)
    assert limits.daily_loss_limit == pytest.approx(-120.0)
    assert limits.kill_drawdown == -0.25
    assert limits.position_cap(2000.0) == pytest.approx(500.0)

    half_kelly = _risk_machine_at(tmp_path, limits=limits, drawdown=-0.10)
    decision = half_kelly.permissions_for_state(RiskState.NORMAL)
    assert decision.kelly_multiplier == 1.0  # neutral direct matrix

    cut = _risk_machine_at(tmp_path, limits=limits, drawdown=-0.18)
    assert cut.state is RiskState.FREEZE_NEW_ENTRIES

    kill = _risk_machine_at(tmp_path, limits=limits, drawdown=-0.25)
    assert kill.state is RiskState.KILL_PROCESS

    daily = _risk_machine_at(
        tmp_path, limits=limits, drawdown=0.0, rolling_pnl=-120.0
    )
    assert daily.state is RiskState.KILL_PROCESS


def test_offensive_ladder_multipliers_reach_the_decision(tmp_path, offensive_policy) -> None:
    limits = RiskLimits.from_policy(offensive_policy, equity=2000.0)
    machine = RiskStateMachine(limits=limits, state_path=str(tmp_path / "risk.json"))
    decision = machine.evaluate(
        RiskMetrics(
            as_of=NOW,
            equity=1800.0,
            high_watermark_equity=2000.0,
            rolling_24h_pnl=0.0,
            drawdown=-0.10,
            gross_exposure=0.0,
            net_exposure=0.0,
            largest_symbol_weight=0.0,
            data_staleness_seconds=0,
            major_reconciliation_breaks=0,
            open_order_count=0,
            api_error_rate=0.0,
            model_artifacts_valid=True,
            broker_available=True,
            # SPEC-W7-01 reviewer B3: an offensive ladder treats UNKNOWN
            # trailing history as FREEZE_NEW_ENTRIES. This test covers the
            # NORMAL half-Kelly rung, so it must supply a known, calm return.
            trailing_7d_loss_pct=0.0,
        )
    )

    assert decision.state is RiskState.NORMAL
    assert decision.kelly_multiplier == pytest.approx(0.5)
    assert decision.edge_hurdle_multiplier == pytest.approx(1.5)

    cut = machine.evaluate(
        dataclasses.replace(
            RiskMetrics(
                as_of=NOW + timedelta(hours=2),
                equity=1640.0,
                high_watermark_equity=2000.0,
                rolling_24h_pnl=0.0,
                drawdown=-0.18,
                gross_exposure=0.0,
                net_exposure=0.0,
                largest_symbol_weight=0.0,
                data_staleness_seconds=0,
                major_reconciliation_breaks=0,
                open_order_count=0,
                api_error_rate=0.0,
                model_artifacts_valid=True,
                broker_available=True,
                trailing_7d_loss_pct=0.0,
            )
        )
    )
    assert cut.state is RiskState.FREEZE_NEW_ENTRIES
    assert cut.directional_cap_multiplier == pytest.approx(0.5)
    assert cut.carry_arb_only is True


# -- reviewer B3: trailing 7d loss + durable 72h freeze latch ---------------


def test_offensive_ladder_trailing_loss_latches_a_durable_72h_freeze(
    tmp_path, offensive_policy
) -> None:
    """End-to-end executor path: -12.5% over 7d -> FREEZE + persisted latch."""
    limits = RiskLimits.from_policy(offensive_policy, equity=1000.0)
    state_path = str(tmp_path / "risk.json")
    machine = RiskStateMachine(limits=limits, state_path=state_path)
    machine.record_equity_snapshot(1000.0, now=NOW - timedelta(days=6, hours=23))

    executor = _make_executor(
        tmp_path,
        risk_machine=machine,
        store=_Store([_pit("alpaca", "AAA", NOW - timedelta(minutes=2))]),
    )
    # Keep the 24h rolling PnL flat at the current equity so this test isolates
    # the trailing-7d rung (a -12.5% one-day drop would correctly trip the
    # daily-loss KILL instead).
    curve = str(tmp_path / "equity_curve.jsonl")
    with open(curve, "w", encoding="utf-8") as fh:
        for hours_ago in (48, config.ROLLING_PNL_WINDOW_HOURS):
            fh.write(
                json.dumps(
                    {
                        "ts": (NOW - timedelta(hours=hours_ago)).isoformat(),
                        "equity": 875.0,
                    }
                )
                + "\n"
            )

    metrics = executor.build_risk_metrics(_Snap(875.0), [], now=NOW)
    assert metrics.trailing_7d_loss_pct == pytest.approx(-0.125)

    decision = machine.evaluate(metrics)

    assert decision.state is RiskState.FREEZE_NEW_ENTRIES
    expected_until = NOW + timedelta(hours=72)
    assert machine.freeze_until == expected_until
    on_disk = json.loads(open(state_path, encoding="utf-8").read())
    assert on_disk["freeze_until"] == expected_until.isoformat()
    assert on_disk["state"] == RiskState.FREEZE_NEW_ENTRIES.value
    assert on_disk["equity_history"]


def test_offensive_ladder_freeze_survives_restart_until_72h(
    tmp_path, offensive_policy
) -> None:
    limits = RiskLimits.from_policy(offensive_policy, equity=1000.0)
    state_path = str(tmp_path / "risk.json")
    machine = RiskStateMachine(limits=limits, state_path=state_path)
    machine.record_equity_snapshot(1000.0, now=NOW - timedelta(days=6, hours=23))
    machine.record_equity_snapshot(875.0, now=NOW)
    triggered = machine.evaluate(
        _risk_metrics_at(
            equity=875.0,
            high_watermark=1000.0,
            trailing_7d=machine.compute_trailing_7d_loss_pct(875.0, now=NOW),
        )
    )
    assert triggered.state is RiskState.FREEZE_NEW_ENTRIES
    assert machine.freeze_until == NOW + timedelta(hours=72)

    # Fresh process, same risk_state.json. The trigger has cleared (-2% over
    # the window), but the durable latch must still freeze new entries.
    reloaded = RiskStateMachine(limits=limits, state_path=state_path)
    assert reloaded.freeze_until == NOW + timedelta(hours=72)

    recovered_at = NOW + timedelta(hours=24)
    reloaded.record_equity_snapshot(1000.0, now=NOW + timedelta(hours=1))
    reloaded.record_equity_snapshot(980.0, now=recovered_at)
    trailing = reloaded.compute_trailing_7d_loss_pct(980.0, now=recovered_at)
    assert trailing == pytest.approx(-0.02)
    still_frozen = reloaded.evaluate(
        _risk_metrics_at(
            as_of=recovered_at,
            equity=980.0,
            high_watermark=1000.0,
            trailing_7d=trailing,
        )
    )
    assert still_frozen.state is RiskState.FREEZE_NEW_ENTRIES
    assert reloaded.freeze_until == NOW + timedelta(hours=72)

    # 73h after the trigger the latch has expired and the trigger is clear.
    released_at = NOW + timedelta(hours=73)
    reloaded.record_equity_snapshot(980.0, now=released_at)
    trailing = reloaded.compute_trailing_7d_loss_pct(980.0, now=released_at)
    assert trailing == pytest.approx(-0.02)
    released = reloaded.evaluate(
        _risk_metrics_at(
            as_of=released_at,
            equity=980.0,
            high_watermark=1000.0,
            trailing_7d=trailing,
        )
    )
    assert released.state is RiskState.NORMAL
    assert reloaded.freeze_until is None


@pytest.mark.parametrize(
    "trailing", [None, float("nan"), float("inf"), float("-inf")]
)
def test_offensive_ladder_unknown_trailing_fails_closed(
    tmp_path, offensive_policy, trailing
) -> None:
    limits = RiskLimits.from_policy(offensive_policy, equity=2000.0)
    machine = _risk_machine_at(tmp_path, limits=limits, trailing_7d=trailing)

    assert machine.state is RiskState.FREEZE_NEW_ENTRIES


def test_offensive_unknown_trailing_never_masks_kill(
    tmp_path, offensive_policy
) -> None:
    limits = RiskLimits.from_policy(offensive_policy, equity=2000.0)
    machine = _risk_machine_at(
        tmp_path, limits=limits, drawdown=-0.25, trailing_7d=None
    )

    assert machine.state is RiskState.KILL_PROCESS


def test_offensive_unknown_trailing_never_masks_liquidation(
    tmp_path, offensive_policy
) -> None:
    limits = RiskLimits.from_policy(offensive_policy, equity=2000.0)
    machine = _risk_machine_at(
        tmp_path, limits=limits, trailing_7d=None, major_breaks=1
    )

    assert machine.state is RiskState.LIQUIDATE_ONLY


def test_corrupt_persisted_equity_history_fails_closed_across_restart(
    tmp_path, offensive_policy
) -> None:
    limits = RiskLimits.from_policy(offensive_policy, equity=2000.0)
    state_path = tmp_path / "risk.json"
    state_path.write_text(
        json.dumps(
            {
                "state": "NORMAL",
                "schema_version": 2,
                "equity_history": "not-a-list",
                "freeze_until": None,
            }
        ),
        encoding="utf-8",
    )

    machine = RiskStateMachine(limits=limits, state_path=str(state_path))
    assert machine._equity_history_corrupt is True
    assert machine.compute_trailing_7d_loss_pct(2000.0, now=NOW) is None
    decision = machine.evaluate(_risk_metrics_at(trailing_7d=None))
    assert decision.state is RiskState.FREEZE_NEW_ENTRIES

    # The corrupt flag must survive a routine save: otherwise the next restart
    # would read a one-sample "history" and compute a fake 0% trailing loss.
    machine._save()
    reloaded = RiskStateMachine(limits=limits, state_path=str(state_path))
    assert reloaded.compute_trailing_7d_loss_pct(2000.0, now=NOW) is None


def test_soak_profile_is_unchanged_and_is_the_step_down_target(
    monkeypatch, tmp_path
) -> None:
    from src.guardrails import _QUARANTINE_STEP_DOWN_PROFILES

    assert "offensive_micro" in _QUARANTINE_STEP_DOWN_PROFILES
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "soak")
    policy = resolve_risk_policy(
        risk_state_path=str(tmp_path / "risk.json"),
        clear_path=str(tmp_path / "clear.json"),
    )
    # ``soak`` remains the $5 / -$10 breaker step-down target.
    assert policy.profile == "soak"
    assert resolve_position_cap(policy, 1000.0) == pytest.approx(5.0)
    assert resolve_daily_loss_threshold(policy, 1000.0) == pytest.approx(-10.0)
