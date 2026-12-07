"""Offline tests for SPEC-W7-06h: live dual-engine market-data refresh & watchdog telemetry."""

from __future__ import annotations

import json
import sys
import types
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from ops import watchdog
from src.broker import Broker
from src.data import PointInTimeFeatureStore, PointInTimeRecord, _is_intraday_bar_record
from src.guardrails import RiskDecision, RiskState
from src.strategist import AllocationMatrix, TargetAllocation
from src.tactical_executor import TacticalExecutor, quote_for_edge


NOW = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)


class _DummyRegistry:
    def verify(self, roles) -> None:
        return None


class _DummyStrategist:
    def __init__(self, targets: dict[str, TargetAllocation] | None = None) -> None:
        self.model_registry = _DummyRegistry()
        self._targets = targets or {}

    def generate_allocation(self, *, as_of: datetime) -> AllocationMatrix:
        return AllocationMatrix(
            as_of=as_of,
            rows=dict(self._targets),
            covariance_version="test",
            feature_snapshot_id="test",
            regime="normal",
        )


@dataclass
class _DummySnapshot:
    equity: float
    positions: dict[str, float]
    settled_cash: float = 10_000.0
    buying_power: float = 10_000.0
    gross_exposure: float = 0.2
    net_exposure: float = 0.2
    internal_weights: dict[str, float] | None = None
    broker_available: bool = True

    def __post_init__(self) -> None:
        if self.internal_weights is None:
            self.internal_weights = {sym: 0.05 for sym in self.positions}

    def weight(self, symbol: str) -> float:
        return float((self.internal_weights or {}).get(symbol, 0.0))


class _DummyPortfolioManager:
    def __init__(self, snapshot: _DummySnapshot) -> None:
        self._snapshot = snapshot
        self.pending_buy_notional: dict[str, float] = {}

    def poll_and_apply_fills(self) -> list:
        return []

    def reconcile_with_broker(self) -> list:
        return []

    def snapshot(self) -> _DummySnapshot:
        return self._snapshot

    def pending_buy_notional_total(self, *, exclude_symbols=()) -> float:
        return 0.0

    def current_position_symbols(self) -> set[str]:
        return set(self._snapshot.positions.keys())

    def internal_fifo_symbols(self) -> set[str]:
        return set(self._snapshot.positions.keys())

    def submit_order_intent(self, intent, *, now=None):
        return None


class _DummyRiskMachine:
    def __init__(self, state: RiskState = RiskState.NORMAL) -> None:
        self.state = state
        self.high_watermark_equity = 100_000.0
        self.equity_anchor = None
        self.last_metrics = None

    def evaluate(self, metrics) -> RiskDecision:
        self.last_metrics = metrics
        return RiskDecision(
            state=self.state,
            previous_state=self.state,
            reason="test",
            allow_new_entries=(self.state == RiskState.NORMAL),
            allow_increase_exposure=(self.state == RiskState.NORMAL),
            allow_reduce_exposure=True,
            force_liquidation=False,
            kill_process=False,
        )

    def record_equity_snapshot(self, equity: float, *, now: datetime) -> None:
        return None

    def compute_trailing_7d_loss_pct(self, equity: float, *, now: datetime) -> float:
        return 0.0


class _FakeBroker:
    def __init__(
        self,
        *,
        snapshots: dict[str, dict] | None = None,
        available: bool = True,
        market_open: bool = True,
        raise_on_snapshots: bool = False,
    ) -> None:
        self._snapshots = snapshots or {}
        self._available = available
        self._market_open = market_open
        self._raise_on_snapshots = raise_on_snapshots
        self.snapshot_calls: list[list[str]] = []
        self.open_orders_ok = True

    def is_available(self) -> bool:
        return self._available

    def get_api_error_rate(self) -> float:
        return 0.0 if self._available else 1.0

    def get_open_order_count(self) -> int:
        return 0

    def get_equity_market_open(self) -> bool:
        return self._market_open

    def get_market_snapshots(self, symbols):
        self.snapshot_calls.append(list(symbols))
        if self._raise_on_snapshots:
            raise RuntimeError("alpaca down")
        return {s: v for s, v in self._snapshots.items() if s in symbols}


def _seed_stale_store(tmp_path: Path) -> PointInTimeFeatureStore:
    store = PointInTimeFeatureStore(str(tmp_path / "feature_store"))
    stale_day = NOW - timedelta(days=2)
    store.upsert_records(
        [
            PointInTimeRecord(
                event_time=stale_day,
                available_at=stale_day,
                source="alpaca",
                entity_id="AAPL",
                field="close",
                value=220.0,
                revision_id=stale_day.date().isoformat(),
            )
        ]
    )
    return store


def _make_broker_stub() -> Broker:
    broker = Broker.__new__(Broker)
    broker._key = "test-key"
    broker._secret = "test-secret"
    broker._paper = True
    broker._last_call_ts = 0.0
    broker._call_log = deque(maxlen=50)
    broker._available = True
    broker._throttle = lambda: None  # type: ignore[method-assign]
    return broker


def _install_fake_alpaca(monkeypatch, *, stock_resp=None, crypto_resp=None, stock_exc=None, crypto_exc=None):
    calls: list[tuple[str, list[str]]] = []

    class _FakeStockReq:
        def __init__(self, symbol_or_symbols):
            self.symbol_or_symbols = list(symbol_or_symbols)

    class _FakeCryptoReq:
        def __init__(self, symbol_or_symbols):
            self.symbol_or_symbols = list(symbol_or_symbols)

    class _FakeStockClient:
        def __init__(self, api_key=None, secret_key=None):
            pass

        def get_stock_snapshot(self, req):
            calls.append(("stock", list(req.symbol_or_symbols)))
            if stock_exc is not None:
                raise stock_exc
            return stock_resp or {}

    class _FakeCryptoClient:
        def get_crypto_snapshot(self, req):
            calls.append(("crypto", list(req.symbol_or_symbols)))
            if crypto_exc is not None:
                raise crypto_exc
            return crypto_resp or {}

    alpaca_mod = types.ModuleType("alpaca")
    data_mod = types.ModuleType("alpaca.data")
    hist_mod = types.ModuleType("alpaca.data.historical")
    req_mod = types.ModuleType("alpaca.data.requests")
    hist_mod.StockHistoricalDataClient = _FakeStockClient  # type: ignore[attr-defined]
    hist_mod.CryptoHistoricalDataClient = _FakeCryptoClient  # type: ignore[attr-defined]
    req_mod.StockSnapshotRequest = _FakeStockReq  # type: ignore[attr-defined]
    req_mod.CryptoSnapshotRequest = _FakeCryptoReq  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "alpaca", alpaca_mod)
    monkeypatch.setitem(sys.modules, "alpaca.data", data_mod)
    monkeypatch.setitem(sys.modules, "alpaca.data.historical", hist_mod)
    monkeypatch.setitem(sys.modules, "alpaca.data.requests", req_mod)
    return calls


# ---------------------------------------------------------------------------
# 1. Broker.get_market_snapshots (mocked alpaca-py, fail-closed validation)
# ---------------------------------------------------------------------------


def test_broker_get_market_snapshots_batches_and_validates(monkeypatch):
    ts_ok = NOW - timedelta(seconds=15)
    ts_naive = datetime(2026, 12, 7, 14, 59, 0)  # naive -> must be rejected

    stock_resp = {
        "AAPL": SimpleNamespace(
            latest_quote=SimpleNamespace(bid_price=225.10, ask_price=225.20, timestamp=ts_ok),
            minute_bar=SimpleNamespace(
                open=225.0, high=225.3, low=224.9, close=225.15, volume=12345.0, timestamp=ts_ok
            ),
            latest_trade=SimpleNamespace(price=225.18, timestamp=ts_ok),
        ),
        "CROSSED": SimpleNamespace(
            latest_quote=SimpleNamespace(bid_price=105.0, ask_price=104.0, timestamp=ts_ok),
            minute_bar=SimpleNamespace(close=-1.0, timestamp=ts_ok),
            latest_trade=SimpleNamespace(price=float("nan"), timestamp=ts_ok),
        ),
        "NAIVE": SimpleNamespace(
            latest_quote=SimpleNamespace(bid_price=10.0, ask_price=10.1, timestamp=ts_naive),
            minute_bar=SimpleNamespace(close=10.05, timestamp=ts_naive),
            latest_trade=SimpleNamespace(price=10.05, timestamp=ts_naive),
        ),
    }
    crypto_resp = {
        "BTC/USD": SimpleNamespace(
            latest_quote=SimpleNamespace(bid_price=90000.0, ask_price=90010.0, timestamp=ts_ok),
            minute_bar=None,
            latest_trade=SimpleNamespace(price=90005.0, timestamp=ts_ok),
        ),
    }

    calls = _install_fake_alpaca(monkeypatch, stock_resp=stock_resp, crypto_resp=crypto_resp)
    broker = _make_broker_stub()
    out = broker.get_market_snapshots(["AAPL", "CROSSED", "NAIVE", "BTC/USD", "AAPL"])

    assert calls == [
        ("stock", ["AAPL", "CROSSED", "NAIVE"]),
        ("crypto", ["BTC/USD"]),
    ]
    assert set(out.keys()) == {"AAPL", "BTC/USD"}
    assert out["AAPL"]["quote"]["bid"] == pytest.approx(225.10)
    assert out["AAPL"]["quote"]["ask"] == pytest.approx(225.20)
    assert out["AAPL"]["minute_bar"]["close"] == pytest.approx(225.15)
    assert out["AAPL"]["latest_trade"]["price"] == pytest.approx(225.18)
    assert out["BTC/USD"]["quote"]["bid"] == pytest.approx(90000.0)
    assert out["BTC/USD"]["latest_trade"]["price"] == pytest.approx(90005.0)
    assert "CROSSED" not in out
    assert "NAIVE" not in out


def test_broker_get_market_snapshots_fails_closed_on_api_error(monkeypatch):
    _install_fake_alpaca(monkeypatch, stock_exc=RuntimeError("503 service unavailable"))
    broker = _make_broker_stub()
    out = broker.get_market_snapshots(["AAPL", "MSFT"])
    assert out == {}
    assert broker.get_api_error_rate() > 0.0


# ---------------------------------------------------------------------------
# 2. TacticalExecutor live market-data refresh & honest telemetry
# ---------------------------------------------------------------------------


def test_executor_live_refresh_updates_staleness_quotes_and_preserves_daily(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setattr(config, "SWEEP_ENABLED", False)
    monkeypatch.setattr(config, "CORE_UNIVERSE", ["AAPL"])
    monkeypatch.setattr(config, "HEDGE_UNIVERSE", [])
    store = _seed_stale_store(tmp_path)
    fresh_ts = NOW - timedelta(seconds=30)
    future_ts = NOW + timedelta(seconds=120)

    broker = _FakeBroker(
        snapshots={
            "AAPL": {
                "quote": {"bid": 225.10, "ask": 225.20, "timestamp": fresh_ts},
                "minute_bar": {
                    "close": 225.15,
                    "high": 225.30,
                    "low": 225.00,
                    "volume": 5000.0,
                    "timestamp": fresh_ts,
                },
                "latest_trade": {"price": 225.17, "timestamp": fresh_ts + timedelta(seconds=5)},
            },
            # Held symbol that was absent from initial store (like SPY/META in prod)
            "SPY": {
                "quote": {"bid": 599.90, "ask": 600.10, "timestamp": fresh_ts},
                "latest_trade": {"price": 600.00, "timestamp": fresh_ts},
            },
            # Future timestamp must be strictly rejected (anti-lookahead)
            "MSFT": {
                "quote": {"bid": 450.0, "ask": 450.2, "timestamp": future_ts},
                "latest_trade": {"price": 450.1, "timestamp": future_ts},
            },
        }
    )
    pm = _DummyPortfolioManager(
        _DummySnapshot(equity=99_500.0, positions={"AAPL": 1.0, "SPY": 1.0, "MSFT": 1.0})
    )
    risk = _DummyRiskMachine()
    live_snap_path = tmp_path / "live_market_snapshot.json"
    save_calls: list[int] = []
    orig_save = store.save_to_disk
    store.save_to_disk = lambda: (save_calls.append(1), orig_save())[1]  # type: ignore[method-assign]

    executor = TacticalExecutor(
        strategist=_DummyStrategist(),
        portfolio_manager=pm,
        feature_store=store,
        risk_machine=risk,
        broker=broker,
        equity_curve_path=str(tmp_path / "equity_curve.jsonl"),
        live_market_data_refresh=True,
        live_snapshot_path=str(live_snap_path),
        store_persist_interval_seconds=900.0,
    )
    executor.run_once(now=NOW)
    out = capsys.readouterr().out

    # Staleness dropped below MAX_DATA_STALENESS_SECONDS before risk evaluation
    assert risk.last_metrics is not None
    assert risk.last_metrics.data_staleness_seconds <= 35

    # Real two-sided quote available in intraday snapshot (not missing_quote)
    intraday = store.build_intraday_snapshot(symbols=["AAPL", "SPY"], as_of=NOW, lookback_minutes=60)
    bid, ask, q_source = quote_for_edge(intraday.frame.loc["AAPL"], 225.17)
    assert q_source == "quote"
    assert bid == pytest.approx(225.10)
    assert ask == pytest.approx(225.20)
    assert intraday.lineage["price_sources"]["AAPL"] == "intraday_close"
    assert intraday.lineage["price_sources"]["SPY"] == "intraday_close"

    # Daily close resolution stays strictly uncontaminated by intraday records
    intraday_recs = [
        rec for rec in store._by_key.values() if rec.entity_id == "AAPL" and _is_intraday_bar_record(rec)
    ]
    assert intraday_recs
    daily_series = store._series(entity_id="AAPL", field="close", as_of=NOW, resolution="daily")
    assert len(daily_series) == 1
    assert float(daily_series.iloc[-1]) == pytest.approx(220.0)

    # Future timestamp MSFT was rejected (zero lookahead)
    assert not any(rec.entity_id == "MSFT" for rec in store._by_key.values())

    # Atomic live snapshot file written cleanly
    saved_snap = json.loads(live_snap_path.read_text(encoding="utf-8"))
    assert saved_snap["fresh_count"] == 2
    assert set(saved_snap["symbols"].keys()) == {"AAPL", "SPY"}

    # [loop] heartbeat + [telemetry] broker-truth lines emitted
    assert "[loop] AAPL: price=225.1700" in out
    assert "[telemetry] engine=dual equity=99500.00 positions=3 submitted=0" in out
    assert "api_error_rate=0.00" in out

    # Second pass within persist interval does NOT rewrite records.jsonl again
    assert len(save_calls) == 1
    executor.run_once(now=NOW + timedelta(seconds=150))
    assert len(save_calls) == 1


def test_executor_live_refresh_disabled_by_default(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "SWEEP_ENABLED", False)
    store = _seed_stale_store(tmp_path)
    broker = _FakeBroker(snapshots={"AAPL": {"latest_trade": {"price": 225.0, "timestamp": NOW}}})
    executor = TacticalExecutor(
        strategist=_DummyStrategist(),
        portfolio_manager=_DummyPortfolioManager(_DummySnapshot(equity=10_000.0, positions={})),
        feature_store=store,
        risk_machine=_DummyRiskMachine(),
        broker=broker,
        equity_curve_path=str(tmp_path / "equity_curve.jsonl"),
    )
    executor.run_once(now=NOW)
    assert broker.snapshot_calls == []


def test_executor_emits_no_fake_heartbeat_on_stale_or_degraded_broker(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setattr(config, "SWEEP_ENABLED", False)
    monkeypatch.setattr(config, "CORE_UNIVERSE", ["AAPL"])
    monkeypatch.setattr(config, "HEDGE_UNIVERSE", [])
    store = _seed_stale_store(tmp_path)
    stale_ts = NOW - timedelta(hours=5)

    broker = _FakeBroker(
        snapshots={"AAPL": {"latest_trade": {"price": 220.0, "timestamp": stale_ts}}},
        available=False,
    )
    pm = _DummyPortfolioManager(
        _DummySnapshot(equity=99_000.0, positions={"AAPL": 1.0}, broker_available=False)
    )
    executor = TacticalExecutor(
        strategist=_DummyStrategist(),
        portfolio_manager=pm,
        feature_store=store,
        risk_machine=_DummyRiskMachine(RiskState.FREEZE_NEW_ENTRIES),
        broker=broker,
        equity_curve_path=str(tmp_path / "equity_curve.jsonl"),
        live_market_data_refresh=True,
        live_snapshot_path=str(tmp_path / "live_snap.json"),
    )
    executor.run_once(now=NOW)
    out = capsys.readouterr().out

    # Stale price MUST NOT emit a [loop] price= heartbeat
    assert "[loop]" not in out
    # Degraded broker MUST emit [telemetry] WITHOUT any broker-truth token
    telemetry_lines = [line for line in out.splitlines() if "[telemetry]" in line]
    assert telemetry_lines
    assert any("[telemetry] engine=dual broker_degraded=true" in line for line in telemetry_lines)
    for line in telemetry_lines:
        for token in watchdog.BROKER_TRUTH_TOKENS:
            assert token not in line


# ---------------------------------------------------------------------------
# 3. Watchdog journal integration (healthy vs degraded fail-closed)
# ---------------------------------------------------------------------------


def test_watchdog_accepts_dual_telemetry_and_rejects_broker_degraded(monkeypatch):
    ts_us = str(int((NOW - timedelta(seconds=60)).timestamp() * 1_000_000))
    healthy_journal = "\n".join(
        [
            json.dumps(
                {
                    "__REALTIME_TIMESTAMP": ts_us,
                    "MESSAGE": "[loop] AAPL: price=225.1700 source=latest_trade age_seconds=25",
                }
            ),
            json.dumps(
                {
                    "__REALTIME_TIMESTAMP": ts_us,
                    "MESSAGE": (
                        "[telemetry] engine=dual equity=99500.00 positions=3 submitted=0 "
                        "risk_state=NORMAL api_error_rate=0.00 data_staleness_seconds=25 market_open=true"
                    ),
                }
            ),
        ]
    )

    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda _argv, *, timeout=15.0: watchdog.CommandResult(
            returncode=0, stdout=healthy_journal, stderr=""
        ),
    )

    reading = watchdog.read_journal_telemetry()
    assert reading.last_telemetry is not None
    assert reading.broker_truth_last is not None
    assert reading.market_data_last is not None
    verdict = watchdog.evaluate_health(
        watchdog.HealthSnapshot(
            now=NOW,
            telemetry_last=reading.last_telemetry,
            broker_truth_last=reading.broker_truth_last,
            market_data_last=reading.market_data_last,
            service_active=True,
            positions_open=True,
            journal_readable=True,
        )
    )
    assert verdict.healthy is True
    assert verdict.exit_code == 0

    degraded_journal = json.dumps(
        {
            "__REALTIME_TIMESTAMP": ts_us,
            "MESSAGE": (
                "[telemetry] engine=dual broker_degraded=true "
                "risk_state=FREEZE_NEW_ENTRIES data_staleness_seconds=18000"
            ),
        }
    )

    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda _argv, *, timeout=15.0: watchdog.CommandResult(
            returncode=0, stdout=degraded_journal, stderr=""
        ),
    )

    deg = watchdog.read_journal_telemetry()
    assert deg.last_telemetry is not None
    assert deg.broker_truth_last is None
    assert deg.market_data_last is None
    verdict_deg = watchdog.evaluate_health(
        watchdog.HealthSnapshot(
            now=NOW,
            telemetry_last=deg.last_telemetry,
            broker_truth_last=deg.broker_truth_last,
            market_data_last=deg.market_data_last,
            service_active=True,
            positions_open=True,
            journal_readable=True,
        )
    )
    assert verdict_deg.healthy is False
    assert verdict_deg.exit_code == 2
    assert "stale_broker_truth" in verdict_deg.reasons
