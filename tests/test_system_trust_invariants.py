"""System-wide Trust & Failure-Class Elimination Invariants (F1..F7).

Every live failure mode and structural bug class uncovered in audit & live
forensics is encoded here as a stateful chaos test, Hypothesis property test,
or static codebase AST guardrail so the entire failure class stays closed.
"""

from __future__ import annotations

import ast
import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hypothesis.strategies as st
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

import config
import ops.intel_collector as intel_collector
import ops.offensive_tournament as offensive_tournament
import ops.venues_paper_runner as venues_paper_runner
import ops.watchdog as watchdog
from src.broker import (
    Broker,
    BrokerTruthOk,
    BrokerTruthUnavailable,
)
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.guardrails import RiskLimits, RiskMetrics, RiskState, RiskStateMachine
from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
from src.llm.ledger import _is_banned_model
from src.system1.client import SystemOneError, validate_system1_model
from src.portfolio_manager import PortfolioManager, PortfolioStateCorruptError
from src.primitives import quantize_equity_limit_price
from src.strategist import AllocationMatrix, TargetAllocation
from src.tactical_executor import TacticalExecutor, apply_turnover_dampening
from src.treasury_sweep import execute_sweep_after_entries
from src.venues.polymarket_paper import PolymarketPaperEngine

REPO_ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


class _ValidRegistry:
    def verify(self, required_roles) -> None:
        del required_roles


class _DummyStrategist:
    def __init__(self, matrix: AllocationMatrix) -> None:
        self._matrix = matrix

    def generate_allocation(self, *, as_of):
        del as_of
        return self._matrix


class _DummyFeatureStore:
    def __init__(self, prices: dict[str, float], *, stale: bool = False) -> None:
        self._prices = prices
        self._stale = stale
        self._by_key: dict = {}

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        del lookback_minutes
        rows = {}
        age = 99999.0 if self._stale else 0.0
        for sym in symbols:
            px = self._prices.get(sym, 100.0)
            rows[sym] = {
                "last_price": px,
                "price_age_seconds": age,
                "bid": px * 0.9995,
                "ask": px * 1.0005,
                "quote_age_seconds": age,
                "spread_bps": 10.0,
                "vwap_distance": 0.0,
                "order_flow_imbalance": 0.0,
                "volume_percentile": 0.5,
                "atr_bps": 40.0,
            }
        from src.data import FeatureSnapshot

        return FeatureSnapshot(
            frame=pd.DataFrame.from_dict(rows, orient="index"),
            as_of=as_of,
            horizon="intraday",
            lineage={},
        )


class _MutableAlpacaClient:
    """Controllable mock of Alpaca TradingClient supporting independent 503 failures."""

    def __init__(self) -> None:
        self.fail_account: bool = False
        self.fail_positions: bool = False
        self.fail_orders: bool = False
        self.fail_fills: bool = False
        self.equity: float = 99350.0
        self.cash: float = 49350.0
        self.positions: list[object] = [
            SimpleNamespace(
                symbol="SPY",
                qty="100",
                market_value="50000.0",
                avg_entry_price="500.0",
                unrealized_pl="0.0",
            )
        ]
        self.fills: list[dict] = [
            {
                "id": "fill-seed-1",
                "order_id": "ord-seed-1",
                "symbol": "SPY",
                "side": "buy",
                "qty": "100",
                "price": "500.0",
                "transaction_time": "2026-12-11T15:00:00Z",
                "type": "fill",
            }
        ]

    def get_account(self):
        if self.fail_account:
            raise ConnectionError("503 Service Unavailable: account")
        return SimpleNamespace(
            id="paper-acct-1",
            equity=str(self.equity),
            cash=str(self.cash),
            account_type="margin",
            shorting_enabled=True,
        )

    def get_all_positions(self):
        if self.fail_positions:
            raise ConnectionError("503 Service Unavailable: positions")
        return list(self.positions)

    def get_orders(self, filter=None, **kwargs):
        del filter, kwargs
        if self.fail_orders:
            raise ConnectionError("503 Service Unavailable: orders")
        return []

    def get(self, endpoint: str, data=None):
        del endpoint, data
        if self.fail_fills:
            raise ConnectionError("503 Service Unavailable: activities")
        return list(self.fills)

    def cancel_orders(self):
        return []


def _make_wired_broker(client: _MutableAlpacaClient) -> Broker:
    broker = Broker.__new__(Broker)
    broker._key = "paper-key"
    broker._secret = "paper-secret"
    broker._client = client
    broker._last_call_ts = 0.0
    broker._last_order_id = None
    broker._last_client_order_id = None
    broker.accounting_ledger = None
    broker._last_account_ok = True
    broker._last_positions_ok = True
    broker._last_open_orders_ok = True
    broker._last_fills_ok = True
    broker._last_submit_ambiguous = False
    broker._call_log = deque(maxlen=20)
    broker._available = True
    broker._cached_account_id = "paper-acct-1"
    broker._throttle = lambda: None  # type: ignore[method-assign]
    return broker


def _build_chaos_limits() -> RiskLimits:
    return RiskLimits(
        max_symbol_weight=0.50,
        max_gross_exposure=2.0,
        max_net_exposure=1.5,
        warn_drawdown=-0.05,
        reduce_drawdown=-0.08,
        liquidate_drawdown=-0.12,
        kill_drawdown=-0.15,
        max_spread_bps=100.0,
        max_data_staleness_seconds=600,
        max_reconciliation_qty_diff=10.0,
        cooldown=timedelta(seconds=300),
        daily_loss_limit=-5000.0,
        max_position_size_abs=1_000_000.0,
        max_open_positions=20,
    )


class _BrokerOutageChaosMachine(RuleBasedStateMachine):
    """Stateful fault-injection machine proving outages cannot corrupt state or trip KILL."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.client = _MutableAlpacaClient()
        self.broker = _make_wired_broker(self.client)
        self.pm_state_path = str(self.root / "portfolio_state.json")
        self.risk_state_path = str(self.root / "risk_state.json")
        self.equity_curve_path = str(self.root / "equity_curve.jsonl")
        self.broker_hb_path = str(self.root / "broker_truth_heartbeat.json")
        self.loop_hb_path = str(self.root / "bot_loop_heartbeat.json")
        self.now = datetime(2026, 12, 12, 18, 0, tzinfo=UTC)  # Saturday maintenance window
        self.broker_hb_ts: str | None = None
        self.fill_seq = 1
        self._init_components()

    def teardown(self) -> None:
        self._tmp.cleanup()

    def _init_components(self) -> None:
        self.pm = PortfolioManager(
            broker=self.broker,
            state_path=self.pm_state_path,
            orders_log_path=str(self.root / "orders.csv"),
            fills_log_path=str(self.root / "fills.csv"),
            trades_log_path=str(self.root / "trades.csv"),
        )
        self.risk = RiskStateMachine(
            limits=_build_chaos_limits(),
            state_path=self.risk_state_path,
        )
        matrix = AllocationMatrix(
            as_of=self.now,
            rows={
                "SPY": TargetAllocation(
                    symbol="SPY",
                    target_weight=0.50,
                    min_weight=0.40,
                    max_weight=0.60,
                    expected_return=0.05,
                    horizon_days=5,
                    direction_bias="long",
                    volatility_ceiling=0.50,
                    rebalance_priority=1,
                    as_of=self.now,
                )
            },
            covariance_version="v1",
            feature_snapshot_id="s1",
            regime="risk_on",
        )
        self.executor = TacticalExecutor(
            strategist=_DummyStrategist(matrix),
            portfolio_manager=self.pm,
            feature_store=_DummyFeatureStore({"SPY": 500.0}),
            risk_machine=self.risk,
            broker=self.broker,
            equity_curve_path=self.equity_curve_path,
            model_registry=_ValidRegistry(),
            broker_heartbeat_path=self.broker_hb_path,
        )

    @initialize()
    def seed_initial_truth(self) -> None:
        bundle = self.broker.fetch_truth_bundle()
        assert isinstance(bundle, BrokerTruthOk)
        self.pm.ingest_truth_bundle(bundle)
        self.broker_hb_ts = self.now.isoformat()
        Path(self.broker_hb_path).write_text(
            json.dumps({"updated_at": self.broker_hb_ts, "broker_available": True}),
            encoding="utf-8",
        )

    def _advance_clock(self, seconds: int = 300) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now

    @rule(drift=st.floats(min_value=-150.0, max_value=200.0, allow_nan=False, allow_infinity=False), add_fill=st.booleans())
    def healthy_tick(self, drift: float, add_fill: bool) -> None:
        now = self._advance_clock()
        self.client.fail_account = False
        self.client.fail_positions = False
        self.client.fail_orders = False
        self.client.fail_fills = False
        self.client.equity = max(98000.0, 99350.0 + float(drift))
        if add_fill:
            self.fill_seq += 1
            fid = f"fill-{self.fill_seq}"
            self.client.fills.append(
                {
                    "id": fid,
                    "order_id": f"ord-{self.fill_seq}",
                    "symbol": "SPY",
                    "side": "buy",
                    "qty": "1",
                    "price": "500.0",
                    "transaction_time": now.isoformat(),
                    "type": "fill",
                }
            )
            qty = 100 + (self.fill_seq - 1)
            self.client.positions[0].qty = str(qty)
            self.client.positions[0].market_value = str(qty * 500.0)
        bundle = self.broker.fetch_truth_bundle()
        assert isinstance(bundle, BrokerTruthOk)
        _, diffs, snap = self.pm.ingest_truth_bundle(bundle)
        metrics = self.executor.build_risk_metrics(snap, diffs, now=now)
        decision = self.risk.evaluate(metrics)
        assert not decision.kill_process
        self.broker_hb_ts = now.isoformat()
        Path(self.broker_hb_path).write_text(
            json.dumps({"updated_at": self.broker_hb_ts, "broker_available": True}),
            encoding="utf-8",
        )
        self.executor._write_loop_heartbeat(now=now, broker_available=True, reason="ok")

    @rule()
    def total_503_outage_tick(self) -> None:
        now = self._advance_clock()
        self.client.fail_account = True
        self.client.fail_positions = True
        self.client.fail_orders = True
        self.client.fail_fills = True
        self.executor.run_once(now=now)
        metrics = RiskMetrics(
            as_of=now,
            equity=0.0,
            high_watermark_equity=99500.0,
            rolling_24h_pnl=-99500.0,
            drawdown=-1.0,
            gross_exposure=0.5,
            net_exposure=0.5,
            largest_symbol_weight=0.5,
            data_staleness_seconds=0,
            major_reconciliation_breaks=0,
            open_order_count=0,
            api_error_rate=1.0,
            model_artifacts_valid=True,
            broker_available=False,
            positions_open=True,
        )
        decision = self.risk.evaluate(metrics)
        assert decision.state in (
            RiskState.FREEZE_NEW_ENTRIES,
            RiskState.REDUCE_RISK,
        )

    @rule()
    def partial_positions_503_tick(self) -> None:
        now = self._advance_clock()
        self.client.fail_account = False
        self.client.fail_positions = True
        self.client.fail_orders = False
        self.client.fail_fills = False
        bundle = self.broker.fetch_truth_bundle()
        assert isinstance(bundle, BrokerTruthUnavailable)
        assert bundle.failed_stage == "positions"
        self.executor._handle_broker_unavailable(reason="positions:ConnectionError", now=now)

    @rule()
    def partial_orders_or_fills_503_tick(self) -> None:
        now = self._advance_clock()
        self.client.fail_account = False
        self.client.fail_positions = False
        self.client.fail_orders = True
        self.client.fail_fills = True
        bundle = self.broker.fetch_truth_bundle()
        assert isinstance(bundle, BrokerTruthUnavailable)
        assert bundle.failed_stage in ("open_orders", "fills")
        self.executor._handle_broker_unavailable(reason=f"{bundle.failed_stage}:err", now=now)

    @rule()
    def simulate_systemd_restart(self) -> None:
        self._init_components()

    @invariant()
    def trust_invariants_hold_on_every_step(self) -> None:
        # 1. Outage NEVER kills process or liquidates portfolio
        assert self.risk.state not in (RiskState.KILL_PROCESS, RiskState.LIQUIDATE_ONLY)
        assert not self.risk.breaker or int(self.risk.breaker.get("trip_count") or 0) == 0
        # 2. FIFO inventory and processed fills are never silently wiped
        assert "fill-seed-1" in self.pm.processed_fill_ids
        assert self.pm.fifo.positions().get("SPY", {}).get("open_qty", 0.0) >= 100.0 - 1e-6
        # 3. Equity curve never stores <= 0 samples
        curve = Path(self.equity_curve_path)
        if curve.exists():
            for line in curve.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                assert float(row["equity"]) > 0.0
        # 4. Broker heartbeat NEVER advances past healthy stamp during outage
        if self.broker_hb_ts is not None and Path(self.broker_hb_path).exists():
            hb = json.loads(Path(self.broker_hb_path).read_text(encoding="utf-8"))
            assert hb["updated_at"] == self.broker_hb_ts
            assert hb["broker_available"] is True


TestBrokerOutageChaos = _BrokerOutageChaosMachine.TestCase
TestBrokerOutageChaos.settings = settings(
    max_examples=25,
    stateful_step_count=15,
    deadline=None,
)


class TestF1BrokerOutageAndCorruptStateInvariants:
    def test_real_verified_drawdown_still_trips_kill_process(self, tmp_path: Path) -> None:
        risk = RiskStateMachine(
            limits=_build_chaos_limits(),
            state_path=str(tmp_path / "risk_state.json"),
        )
        t0 = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
        # Healthy initial sample sets HWM = 100k
        d1 = risk.evaluate(
            RiskMetrics(
                as_of=t0,
                equity=100_000.0,
                high_watermark_equity=100_000.0,
                rolling_24h_pnl=0.0,
                drawdown=0.0,
                gross_exposure=0.5,
                net_exposure=0.5,
                largest_symbol_weight=0.5,
                data_staleness_seconds=0,
                major_reconciliation_breaks=0,
                open_order_count=0,
                api_error_rate=0.0,
                model_artifacts_valid=True,
                broker_available=True,
                positions_open=True,
            )
        )
        assert d1.state == RiskState.NORMAL

        # Genuine 16% verified loss with broker_available=True MUST still kill
        d2 = risk.evaluate(
            RiskMetrics(
                as_of=t0 + timedelta(minutes=5),
                equity=84_000.0,
                high_watermark_equity=100_000.0,
                rolling_24h_pnl=-16_000.0,
                drawdown=-0.16,
                gross_exposure=0.5,
                net_exposure=0.5,
                largest_symbol_weight=0.5,
                data_staleness_seconds=0,
                major_reconciliation_breaks=0,
                open_order_count=0,
                api_error_rate=0.0,
                model_artifacts_valid=True,
                broker_available=True,
                positions_open=True,
            )
        )
        assert d2.state == RiskState.KILL_PROCESS
        assert d2.kill_process is True

    def test_corrupt_portfolio_state_json_raises_fail_closed(self, tmp_path: Path) -> None:
        bad_state = tmp_path / "portfolio_state.json"
        bad_state.write_text("{corrupt_truncated", encoding="utf-8")
        with pytest.raises(PortfolioStateCorruptError):
            PortfolioManager(
                broker=_make_wired_broker(_MutableAlpacaClient()),
                state_path=str(bad_state),
            )


class TestF2WatchdogSessionAndLivenessInvariants:
    @pytest.mark.parametrize(
        ("unit_active", "market_open", "broker_hb_fresh", "loop_hb_fresh", "expected_exit"),
        [
            # Unit dead -> ALWAYS critical
            (False, False, True, True, 2),
            (False, True, True, True, 2),
            # Market open & stale broker truth -> critical even if loop is alive
            (True, True, False, True, 2),
            (True, True, False, False, 2),
            (True, True, True, True, 0),
            # Market closed & stale broker truth + fresh loop -> upstream maintenance OK (0)
            (True, False, False, True, 0),
            # Market closed & BOTH stale -> bot loop wedged -> critical (2)
            (True, False, False, False, 2),
        ],
    )
    def test_watchdog_truth_table(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        unit_active: bool,
        market_open: bool,
        broker_hb_fresh: bool,
        loop_hb_fresh: bool,
        expected_exit: int,
    ) -> None:
        now = datetime(2026, 6, 1, 15, 0, tzinfo=UTC) if market_open else datetime(2026, 12, 12, 18, 0, tzinfo=UTC)
        monkeypatch.setattr(
            watchdog,
            "read_service_active",
            lambda **_kw: (unit_active, "active" if unit_active else "failed"),
        )
        models = tmp_path / "models"
        models.mkdir()
        (models / "portfolio_state.json").write_text(
            json.dumps({"fifo": {"SPY": [[100.0, 500.0]]}}), encoding="utf-8"
        )
        broker_ts = now - (timedelta(seconds=30) if broker_hb_fresh else timedelta(hours=2))
        loop_ts = now - (timedelta(seconds=30) if loop_hb_fresh else timedelta(hours=2))
        (models / "broker_truth_heartbeat.json").write_text(
            json.dumps({"updated_at": broker_ts.isoformat(), "broker_available": True}),
            encoding="utf-8",
        )
        (models / "bot_loop_heartbeat.json").write_text(
            json.dumps(
                {
                    "updated_at": loop_ts.isoformat(),
                    "loop_alive": True,
                    "broker_available": broker_hb_fresh,
                }
            ),
            encoding="utf-8",
        )
        verdict = watchdog.evaluate_bot_health(repo_root=tmp_path, now=now)
        assert verdict.exit_code == expected_exit
        if unit_active and not market_open and not broker_hb_fresh and loop_hb_fresh:
            assert "upstream_maintenance_market_closed" in verdict.reasons

    def test_watchdog_cli_simulate_silence_exits_2(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "ops" / "watchdog.py"),
                "--once",
                "--no-alert",
                "--simulate-silence",
                "31m",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2


class TestF3PitStoreIncrementalAppendInvariants:
    def test_append_records_preserves_inode_o_k_and_cleans_stale_tmps(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "feature_store"
        store_dir.mkdir(parents=True)
        records_path = store_dir / config.PIT_RECORDS_FILENAME

        t0 = datetime(2026, 6, 1, 14, 0, tzinfo=UTC)
        # Seed ~1.5 MB baseline file
        line = json.dumps(
            {
                "event_time": t0.isoformat(),
                "available_at": t0.isoformat(),
                "source": "seed",
                "entity_id": "SPY",
                "field": "close",
                "value": 500.0,
                "revision_id": 0,
                "confidence": 1.0,
                "retrieved_at": t0.isoformat(),
                "padding": "x" * 180,
            }
        ) + "\n"
        records_path.write_text(line * 4500, encoding="utf-8")
        ino_before = records_path.stat().st_ino
        size_before = records_path.stat().st_size
        assert size_before > 1_000_000

        stale_tmp = store_dir / "records_orphan_old.tmp"
        stale_tmp.write_text("stale", encoding="utf-8")
        old_ts = time.time() - 7200.0
        os.utime(stale_tmp, (old_ts, old_ts))

        fresh_tmp = store_dir / "records_inflight_fresh.tmp"
        fresh_tmp.write_text("fresh", encoding="utf-8")

        store = PointInTimeFeatureStore(str(store_dir))
        new_batch = [
            PointInTimeRecord(
                event_time=t0 + timedelta(minutes=i + 1),
                available_at=t0 + timedelta(minutes=i + 1),
                source="live_intel",
                entity_id="SPY",
                field="intel:sentiment",
                value=0.1 * (i + 1),
                revision_id=i + 1,
                confidence=0.95,
            )
            for i in range(5)
        ]
        written = store.append_records_to_disk(new_batch)
        assert written == 5
        assert records_path.stat().st_ino == ino_before
        delta_bytes = records_path.stat().st_size - size_before
        assert 100 < delta_bytes < 4096
        assert not stale_tmp.exists()
        assert fresh_tmp.exists()

        reloaded = PointInTimeFeatureStore(str(store_dir))
        loaded = reloaded.load_from_disk()
        assert loaded >= 6
        df = reloaded.query_asof(
            entity_ids=["SPY"],
            fields=["intel:sentiment"],
            as_of=t0 + timedelta(minutes=10),
        )
        assert float(df.loc["SPY", "intel:sentiment"]) == pytest.approx(0.5)


class TestF4HonestHealthAndZeroFabricationInvariants:
    def test_intel_collector_never_launders_static_gpr_into_healthy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t_obs = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
        raw_gpr = {"gpr_shock_z": 0.4, "natural_key": "gpr-static-1"}
        static_gpr = SimpleNamespace(
            events=[
                IntelEvent(
                    event_id=compute_event_id("gpr", "gpr-static-1", t_obs),
                    source="gpr",
                    source_version="1.0",
                    event_time=t_obs,
                    available_at=t_obs,
                    retrieved_at=t_obs,
                    entity_ids=(),
                    title="GPR daily",
                    body="GPR daily observation",
                    url="https://example.invalid/gpr",
                    content_hash=compute_content_hash(raw_gpr),
                    revision_id="rev-1",
                    raw=raw_gpr,
                    ontology_version="1.0.0",
                    filter_version="4g-v1",
                )
            ]
        )
        monkeypatch.setattr(intel_collector, "fetch_alpaca_news", lambda **_kw: (_ for _ in ()).throw(TimeoutError("alpaca down")))
        monkeypatch.setattr(intel_collector, "fetch_gpr", lambda **_kw: static_gpr)
        monkeypatch.setattr(intel_collector, "fetch_8k_events", lambda **_kw: (_ for _ in ()).throw(TimeoutError("sec down")))
        monkeypatch.setattr(intel_collector, "fetch_gdelt_events", lambda **_kw: (_ for _ in ()).throw(TimeoutError("gdelt down")))

        class _FailFred:
            def __init__(self, **_kw) -> None:
                pass

            def fetch_series(self, *_a, **_kw):
                raise TimeoutError("fred down")

        monkeypatch.setattr(intel_collector, "FredConnector", _FailFred)
        monkeypatch.setattr(
            intel_collector,
            "run_sovereign_oracle",
            lambda **_kw: {"regime": "NEUTRAL", "feed_counts": {}, "errors": []},
        )

        status = intel_collector.collect_live_intel(
            repo_root=tmp_path,
            models_dir=tmp_path / "models",
            feature_store_dir=tmp_path / "feature_store",
            symbols=["SPY"],
            now=datetime(2026, 12, 12, 18, 0, tzinfo=UTC),
            deadline_seconds=20.0,
        )
        assert status["healthy"] is False
        assert "fred_liquidity" in status["degraded_feeds"]
        assert "alpaca_news" in status["degraded_feeds"]

    def test_pm_runner_skips_missing_close_time_without_2026_fabrication(
        self, tmp_path: Path
    ) -> None:
        now = datetime(2026, 12, 12, 18, 0, tzinfo=UTC)

        class _OkFetcher:
            def fetch_book(self, token_id: str, *, market_id: str, now: datetime):
                raise AssertionError(f"fetch_book must not be called for market without close_time: {market_id} / {token_id} @ {now}")

        engine = PolymarketPaperEngine(
            blind_log_path=tmp_path / "pm_blind.jsonl",
            scoring_db_path=tmp_path / "scoring.db",
            positions_db_path=tmp_path / "positions.db",
        )
        try:
            state: dict = {"pm": {}}
            res = venues_paper_runner.run_pm_cycle(
                state=state,
                pm_engine=engine,
                fetcher=_OkFetcher(),  # type: ignore[arg-type]
                routed_pm_equity=10_000.0,
                markets=[
                    {
                        "market_id": "mkt-no-close",
                        "token_id": "tok-no-close",
                        "question": "Missing close time?",
                        "category": "macro",
                        "close_time": None,
                    }
                ],
                now=now,
            )
            assert res["skipped_missing_close_time"] == 1
            assert res["opened"] == 0
            assert len(engine.open_positions) == 0
        finally:
            engine.close()

    def test_offensive_tournament_paper_mode_zero_missing_and_isolated_sleeves(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models = tmp_path / "models"
        models.mkdir()
        for fname in (
            "account_ledger.paper.db",
            "scoring.db",
            "polymarket_positions.db",
            "llm_budget_ledger.db",
            "system1_budget_ledger.db",
        ):
            with sqlite3.connect(str(models / fname)) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)")
                conn.commit()

        hl_db = models / "hl_paper.db"
        with sqlite3.connect(str(hl_db)) as conn:
            conn.execute(
                """CREATE TABLE hl_sleeve_state (
                    sleeve TEXT PRIMARY KEY,
                    realized_pnl_usd REAL,
                    fees_usd REAL,
                    funding_usd REAL,
                    round_trips INTEGER
                )"""
            )
            conn.execute(
                """CREATE TABLE hl_positions (
                    position_id TEXT PRIMARY KEY,
                    sleeve TEXT,
                    status TEXT
                )"""
            )
            conn.executemany(
                "INSERT INTO hl_sleeve_state VALUES (?, ?, ?, ?, ?)",
                [
                    ("2A", 123.45, 2.0, 1.0, 4),
                    ("2B", -67.89, 1.5, 0.0, 2),
                ],
            )
            conn.executemany(
                "INSERT INTO hl_positions VALUES (?, ?, ?)",
                [
                    ("p1", "2A", "CLOSED"),
                    ("p2", "2B", "OPEN"),
                ],
            )
            conn.commit()

        discovered = dict(offensive_tournament.discover_ledgers(models, paper_mode=True))
        assert "account_ledger_live" not in discovered
        assert "positions" not in discovered
        assert "account_ledger" not in discovered

        monkeypatch.setattr(config, "PAPER", True)
        scorecard = offensive_tournament.build_scorecard(models)
        missing = sum(1 for l in scorecard.ledgers if l.status == "missing")
        assert missing == 0
        assert scorecard.engines["2A"]["realized_pnl_usd"] == pytest.approx(123.45)
        assert scorecard.engines["2B"]["realized_pnl_usd"] == pytest.approx(-67.89)

    def test_gdelt_context_url_parenthesizes_boolean_or_queries(self) -> None:
        from urllib.parse import parse_qs, urlparse

        from src.intel.connectors.gdelt import _build_context_url

        raw = parse_qs(
            urlparse(_build_context_url("Federal Reserve OR inflation", max_records=6)).query
        )["query"]
        assert raw == ["(Federal Reserve OR inflation)"]

        already = parse_qs(
            urlparse(_build_context_url("(Federal Reserve OR inflation)", max_records=6)).query
        )["query"]
        assert already == ["(Federal Reserve OR inflation)"]

        plain = parse_qs(
            urlparse(_build_context_url("corporate sector", max_records=6)).query
        )["query"]
        assert plain == ["corporate sector"]


class TestF5ExecutionSettlementAndReduceOnlyInvariants:
    @given(
        price=st.floats(min_value=0.05, max_value=2500.0, allow_nan=False, allow_infinity=False),
        side=st.sampled_from(["buy", "sell"]),
    )
    def test_rule_612_tick_quantization_property(self, price: float, side: str) -> None:
        q = quantize_equity_limit_price(price, side)
        assert math.isfinite(q) and q > 0.0
        dec = Decimal(str(q))
        exp = int(dec.as_tuple().exponent)
        if q >= 1.0:
            assert exp >= -2
        else:
            assert exp >= -4

    @given(
        current_weight=st.floats(min_value=0.02, max_value=0.50, allow_nan=False, allow_infinity=False),
        reduce_frac=st.floats(min_value=0.05, max_value=1.0, allow_nan=False, allow_infinity=False),
        sign=st.sampled_from([1.0, -1.0]),
    )
    def test_reduce_only_never_damped_or_cooled_down(
        self, current_weight: float, reduce_frac: float, sign: float
    ) -> None:
        now = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
        w0 = sign * current_weight
        delta = -w0 * reduce_frac
        damped, blocked = apply_turnover_dampening(
            delta,
            last_increase_at=now - timedelta(seconds=1),
            now=now,
            current_weight=w0,
            enabled=True,
            factor=0.25,
            cooldown_seconds=3600.0,
        )
        assert blocked is False
        assert damped == pytest.approx(delta)

    def test_exposure_increase_damped_and_blocked_during_cooldown(self) -> None:
        now = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
        damped_cold, blocked_cold = apply_turnover_dampening(
            -0.08,
            last_increase_at=None,
            now=now,
            current_weight=-0.05,
            enabled=True,
            factor=0.5,
            cooldown_seconds=600.0,
        )
        assert blocked_cold is False and damped_cold == pytest.approx(-0.04)

        damped_hot, blocked_hot = apply_turnover_dampening(
            0.08,
            last_increase_at=now - timedelta(seconds=30),
            now=now,
            current_weight=0.05,
            enabled=True,
            factor=0.5,
            cooldown_seconds=600.0,
        )
        assert blocked_hot is True and damped_hot == 0.0

    def test_stale_price_blocks_discretionary_exit_but_allows_force_liquidation(
        self, tmp_path: Path
    ) -> None:
        now = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
        client = _MutableAlpacaClient()
        broker = _make_wired_broker(client)
        submitted_intents: list = []
        broker.submit_order_intent = lambda intent, *_args, **_kw: submitted_intents.append(intent) or "oid-1"  # type: ignore[method-assign]
        broker.get_market_snapshots = lambda syms: {}  # type: ignore[attr-defined]
        broker.get_last_price = lambda sym: None  # type: ignore[method-assign]

        pm = PortfolioManager(
            broker=broker,
            state_path=str(tmp_path / "pf.json"),
            orders_log_path=str(tmp_path / "o.csv"),
            fills_log_path=str(tmp_path / "f.csv"),
            trades_log_path=str(tmp_path / "t.csv"),
        )
        bundle = broker.fetch_truth_bundle()
        assert isinstance(bundle, BrokerTruthOk)
        pm.ingest_truth_bundle(bundle)
        snap = pm.snapshot()

        risk = RiskStateMachine(
            limits=_build_chaos_limits(),
            state_path=str(tmp_path / "risk.json"),
        )
        alloc = AllocationMatrix(
            as_of=now,
            rows={
                "SPY": TargetAllocation(
                    symbol="SPY",
                    target_weight=0.0,
                    min_weight=-0.05,
                    max_weight=0.05,
                    expected_return=0.0,
                    horizon_days=5,
                    direction_bias="flat",
                    volatility_ceiling=0.50,
                    rebalance_priority=1,
                    as_of=now,
                )
            },
            covariance_version="v1",
            feature_snapshot_id="s1",
            regime="neutral",
        )
        exe = TacticalExecutor(
            strategist=_DummyStrategist(alloc),
            portfolio_manager=pm,
            feature_store=_DummyFeatureStore({"SPY": 500.0}, stale=True),
            risk_machine=risk,
            broker=broker,
            equity_curve_path=str(tmp_path / "eq.jsonl"),
            model_registry=_ValidRegistry(),
            broker_heartbeat_path=str(tmp_path / "hb.json"),
        )

        # 1. Discretionary exit on stale quote -> REFUSED
        normal_dec = risk.permissions_for_state(RiskState.NORMAL)
        assert (
            exe.process_symbol(
                symbol="SPY",
                allocation=alloc,
                snapshot=snap,
                risk_decision=normal_dec,
                now=now,
            )
            is None
        )
        assert submitted_intents == []

        # 2. Emergency LIQUIDATE_ONLY -> uses position_mark fallback to flatten
        liq_dec = risk.permissions_for_state(RiskState.LIQUIDATE_ONLY)
        intent = exe.process_symbol(
            symbol="SPY",
            allocation=alloc,
            snapshot=snap,
            risk_decision=liq_dec,
            now=now,
        )
        assert intent is not None and intent.reduce_only is True

    def test_treasury_sweep_fails_closed_on_broken_ledger_or_withdrawable(self) -> None:
        now = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)
        calls: list = []

        class _BrokenLedgerBroker:
            def get_accounting_ledger(self):
                return None

            def get_equity(self):
                return 50_000.0

            def get_withdrawable_cash(self):
                return 25_000.0

            def get_all_positions(self):
                return {}

            def list_open_orders(self):
                return []

        res = execute_sweep_after_entries(
            broker=_BrokenLedgerBroker(),
            now=now,
            submit=lambda intent: calls.append(intent),
            settled_cash=40_000.0,
            market_open=True,
            sgov_price=100.5,
            sgov_bid=100.49,
            sgov_ask=100.51,
            sgov_quote_age_seconds=0.0,
        )
        assert res.plan.action == "hold"
        assert calls == []

        class _RaisingWithdrawableBroker:
            def get_accounting_ledger(self):
                return SimpleNamespace(unsettled_proceeds=lambda: 0.0)

            def get_equity(self):
                return 50_000.0

            def get_withdrawable_cash(self):
                raise RuntimeError("503 withdrawable")

            def get_all_positions(self):
                return {}

            def list_open_orders(self):
                return []

        res2 = execute_sweep_after_entries(
            broker=_RaisingWithdrawableBroker(),
            now=now,
            submit=lambda intent: calls.append(intent),
            settled_cash=40_000.0,
            market_open=True,
            sgov_price=100.5,
            sgov_bid=100.49,
            sgov_ask=100.51,
            sgov_quote_age_seconds=0.0,
        )
        assert res2.plan.action == "hold"
        assert calls == []


class TestF6F7StaticCodebaseGuardrails:
    def _prod_py_files(self) -> list[Path]:
        files = list(REPO_ROOT.glob("*.py"))
        files.extend((REPO_ROOT / "src").rglob("*.py"))
        files.extend((REPO_ROOT / "ops").rglob("*.py"))
        return sorted(p for p in files if p.is_file())

    def test_no_v1_legacy_execution_or_bot_state_json_anywhere(self) -> None:
        for path in self._prod_py_files():
            text = path.read_text(encoding="utf-8")
            assert "bot_state.json" not in text, f"Retired bot_state.json in {path}"
            assert "LegacyStateFileError" not in text, f"Retired LegacyStateFileError in {path}"
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name != "src.execution", f"Banned src.execution import in {path}"
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    assert mod != "src.execution", f"Banned src.execution from-import in {path}"
                    if mod == "src":
                        assert all(a.name != "execution" for a in node.names), path

    def test_banned_models_enforced_and_absent_from_prod_code(self) -> None:
        banned_literals = (
            "z-ai/glm-5.3-flash",
            "openai/gpt-6.1-terra",
            "anthropic/claude-opus-4.8",
            "google/gemini-3.5-ultra",
        )
        allow_def_files = {
            REPO_ROOT / "src" / "llm" / "router.py",
            REPO_ROOT / "src" / "llm" / "ledger.py",
            REPO_ROOT / "src" / "system1" / "client.py",
            REPO_ROOT / "config.py",
        }
        for path in self._prod_py_files():
            if path in allow_def_files:
                continue
            text = path.read_text(encoding="utf-8")
            for lit in banned_literals:
                assert lit not in text, f"Banned model {lit} found in {path}"

        assert _is_banned_model("z-ai/glm-5.3-flash") is True
        assert _is_banned_model("z-ai/glm-5.3-flash-20260501") is True
        assert _is_banned_model("openai/gpt-6.1-terra") is True
        with pytest.raises(SystemOneError):
            validate_system1_model("z-ai/glm-5.3-flash")

    def test_no_fabricated_pm_year_end_timestamp(self) -> None:
        for folder in (REPO_ROOT / "src", REPO_ROOT / "ops"):
            for path in folder.rglob("*.py"):
                text = path.read_text(encoding="utf-8")
                assert "datetime(2026, 12, 31" not in text, f"Fabricated close_time in {path}"

    def test_portfolio_manager_load_state_never_silently_passes_exceptions(self) -> None:
        pm_path = REPO_ROOT / "src" / "portfolio_manager.py"
        tree = ast.parse(pm_path.read_text(encoding="utf-8"), filename=str(pm_path))
        load_state_fn = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_load_state":
                load_state_fn = node
                break
        assert load_state_fn is not None
        for node in ast.walk(load_state_fn):
            if isinstance(node, ast.ExceptHandler):
                assert not all(
                    isinstance(stmt, ast.Pass) for stmt in node.body
                ), "_load_state must not silently pass on exception"
