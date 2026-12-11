"""Regression & Hypothesis property tests reproducing live production error classes.

Each test class reproduces a live production error observed on /opt/financebot and
proves the ENTIRE class of error (not just the single incident) cannot recur:

  CLASS-1 (Treasury sweep risk deadlock):
      Cash-equivalent treasury sweep (`SGOV`) counted in risk exposure metrics
      (`largest_symbol_weight`, `gross_exposure`, `net_exposure`), tripping
      `REDUCE_RISK` permanently and blocking all strategy entries.

  CLASS-2 (Mutation-only mtime / zero-margin cadence watchdog false positives):
      Watchdog checking mutation-only file mtimes (`portfolio_state.json`,
      `account_ledger*.db`) without heartbeat / sync-cursor freshness, reading
      stale legacy `inventory_state.json` ahead of live `portfolio_state.json`,
      and zero-margin intervals (`900s == 900s`).

  CLASS-3 (SEC Rule 612 sub-penny equity limits & non-RFC-8259 NaN/Inf JSON):
      Sub-penny US equity limit prices produced by `src/edge.py`, and literal
      `NaN`/`Infinity` leaking into `breakdown_json` / crashing strict JSON
      serializers such as `dashboard_v16.py`.
"""

from __future__ import annotations

import inspect
import json
import math
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st

import config


def _strict_json_loads(raw: str):
    def _reject_constant(token: str):
        raise ValueError(f"Non-RFC-8259 JSON constant emitted: {token!r}")

    return json.loads(raw, parse_constant=_reject_constant)


def _assert_sec_rule_612_tick(price: float, label: str = "price") -> None:
    assert math.isfinite(price) and price > 0.0, f"{label} must be finite positive, got {price!r}"
    d = Decimal(str(price))
    tick = Decimal("0.01") if d >= Decimal("1.00") else Decimal("0.0001")
    assert d % tick == Decimal("0"), f"{label}={price!r} violates SEC Rule 612 tick {tick}"


# ---------------------------------------------------------------------------
# CLASS-1: Cash-equivalent treasury sweep (`SGOV`) excluded from risk limits
# ---------------------------------------------------------------------------


class TestClass1TreasurySweepRiskExclusion:
    def _make_executor_and_machine(self, tmp_path: Path, *, equity: float = 99353.69):
        from src.guardrails import RiskLimits, RiskStateMachine, resolve_risk_policy
        from src.tactical_executor import TacticalExecutor

        prev_prof = os.environ.get("FINANCEBOT_RISK_PROFILE")
        os.environ["FINANCEBOT_RISK_PROFILE"] = "offensive_paper"
        try:
            policy = resolve_risk_policy(risk_state_path=str(tmp_path / "risk_state.json"))
        finally:
            if prev_prof is None:
                os.environ.pop("FINANCEBOT_RISK_PROFILE", None)
            else:
                os.environ["FINANCEBOT_RISK_PROFILE"] = prev_prof
        limits = RiskLimits.from_policy(policy, equity=equity, universe_size=9)
        rm = RiskStateMachine(
            limits=limits,
            state_path=str(tmp_path / "risk_state.json"),
        )
        # Seed 24h anchor in both RiskStateMachine AND equity_curve.jsonl so rolling 24h window is complete.
        t0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
        rm.record_equity_snapshot(equity, now=t0)
        eq_curve = tmp_path / "equity_curve.jsonl"
        eq_curve.write_text(
            json.dumps({"ts": t0.isoformat(), "equity": equity}) + "\n",
            encoding="utf-8",
        )

        dummy_broker = SimpleNamespace(
            list_open_orders=lambda: [],
            get_open_orders=lambda: [],
            api_error_rate=lambda: 0.0,
        )
        dummy_pm = SimpleNamespace(
            broker=dummy_broker,
            current_position_symbols=lambda: set(),
            internal_fifo_symbols=lambda: set(),
        )
        dummy_store = SimpleNamespace(
            latest_timestamp=lambda sym=None: datetime(2026, 12, 11, 15, 21, tzinfo=timezone.utc)
        )
        dummy_strat = SimpleNamespace(
            is_apex=True,
            config=SimpleNamespace(core_universe=("SPY", "QQQ", "XLE", "IEF")),
            model_registry=SimpleNamespace(verify=lambda roles=None: True),
        )
        ex = TacticalExecutor(
            strategist=dummy_strat,
            portfolio_manager=dummy_pm,
            feature_store=dummy_store,
            risk_machine=rm,
            broker=dummy_broker,
            equity_curve_path=str(eq_curve),
        )
        ex._model_artifacts_valid = lambda: True  # type: ignore[method-assign]
        ex._data_staleness_seconds = lambda snapshot, now: 0  # type: ignore[method-assign]
        ex._broker_available = lambda snapshot: True  # type: ignore[method-assign]
        return ex, rm

    def test_repro_sgov_cash_sweep_does_not_trip_reduce_risk_deadlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Reproduces live 2026-12-11 15:21 incident: 79.95% SGOV sweep locked bot in REDUCE_RISK."""
        from src.guardrails import RiskState
        from src.portfolio_manager import BrokerPosition, PortfolioSnapshot

        monkeypatch.setattr(config, "SWEEP_ENABLED", True)
        monkeypatch.setattr(config, "SWEEP_SYMBOL", "SGOV")

        ex, rm = self._make_executor_and_machine(tmp_path, equity=99353.69)
        now = datetime(2026, 12, 11, 15, 21, 18, tzinfo=timezone.utc)
        positions = {
            "SGOV": BrokerPosition(symbol="SGOV", quantity=790.0, market_value=79434.50, avg_entry_price=100.55, unrealized_pnl=0.0),
            "XLE": BrokerPosition(symbol="XLE", quantity=52.847875, market_value=3114.85, avg_entry_price=58.94, unrealized_pnl=0.0),
            "BITI": BrokerPosition(symbol="BITI", quantity=35.643922, market_value=650.15, avg_entry_price=18.24, unrealized_pnl=0.0),
        }
        equity = 99353.69
        weights = {sym: p.market_value / equity for sym, p in positions.items()}
        snap = PortfolioSnapshot(
            as_of=now,
            equity=equity,
            cash=16154.19,
            positions=positions,
            internal_weights=weights,
            gross_exposure=sum(abs(w) for w in weights.values()),
            net_exposure=sum(weights.values()),
            realized_pnl=0.0,
            unrealized_pnl=0.0,
        )

        metrics = ex.build_risk_metrics(snap, [], now=now)
        decision = rm.evaluate(metrics)

        assert metrics.largest_symbol_weight == pytest.approx(3114.85 / equity, rel=1e-4)
        assert metrics.gross_exposure == pytest.approx((3114.85 + 650.15) / equity, rel=1e-4)
        assert metrics.net_exposure == pytest.approx((3114.85 + 650.15) / equity, rel=1e-4)
        assert decision.state == RiskState.NORMAL, f"Expected NORMAL, got {decision.state} ({decision.reason})"
        assert decision.allow_increase_exposure is True

    @given(
        sgov_w=st.floats(min_value=0.0, max_value=0.95, allow_nan=False, allow_infinity=False),
        xle_w=st.floats(min_value=0.0, max_value=0.14, allow_nan=False, allow_infinity=False),
        ief_w=st.floats(min_value=0.0, max_value=0.14, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=25, deadline=None)
    def test_property_any_sgov_sweep_size_preserves_normal_risk_while_risky_breach_still_trips(
        self, sgov_w: float, xle_w: float, ief_w: float
    ):
        """For any SGOV weight in [0, 95%], compliant risk legs stay NORMAL; non-SGOV breach still trips."""
        import tempfile
        from src.guardrails import RiskState
        from src.portfolio_manager import BrokerPosition, PortfolioSnapshot

        old_enabled = config.SWEEP_ENABLED
        old_sym = config.SWEEP_SYMBOL
        config.SWEEP_ENABLED = True
        config.SWEEP_SYMBOL = "SGOV"
        try:
            with tempfile.TemporaryDirectory() as td:
                ex, rm = self._make_executor_and_machine(Path(td), equity=100_000.0)
                now = datetime(2026, 12, 11, 15, 30, tzinfo=timezone.utc)
                equity = 100_000.0
                positions = {
                    "SGOV": BrokerPosition(symbol="SGOV", quantity=100.0, market_value=sgov_w * equity, avg_entry_price=100.0, unrealized_pnl=0.0),
                    "XLE": BrokerPosition(symbol="XLE", quantity=10.0, market_value=xle_w * equity, avg_entry_price=60.0, unrealized_pnl=0.0),
                    "IEF": BrokerPosition(symbol="IEF", quantity=10.0, market_value=ief_w * equity, avg_entry_price=90.0, unrealized_pnl=0.0),
                }
                weights = {"SGOV": sgov_w, "XLE": xle_w, "IEF": ief_w}
                snap = PortfolioSnapshot(
                    as_of=now,
                    equity=equity,
                    cash=max(0.0, equity * (1.0 - sgov_w - xle_w - ief_w)),
                    positions=positions,
                    internal_weights=weights,
                    gross_exposure=sgov_w + xle_w + ief_w,
                    net_exposure=sgov_w + xle_w + ief_w,
                    realized_pnl=0.0,
                    unrealized_pnl=0.0,
                )
                metrics = ex.build_risk_metrics(snap, [], now=now)
                decision = rm.evaluate(metrics)
                assert decision.state == RiskState.NORMAL, (
                    f"SGOV={sgov_w:.3f}, XLE={xle_w:.3f}, IEF={ief_w:.3f} tripped {decision.state}: {decision.reason}"
                )
                assert metrics.largest_symbol_weight == pytest.approx(max(xle_w, ief_w), abs=1e-9)

                # Now verify a REAL risky breach (SPY=0.25 > 0.15) STILL trips REDUCE_RISK!
                bad_weights = {"SGOV": sgov_w, "SPY": 0.25}
                bad_snap = PortfolioSnapshot(
                    as_of=now + timedelta(minutes=3),
                    equity=equity,
                    cash=0.0,
                    positions={
                        "SGOV": BrokerPosition(symbol="SGOV", quantity=100.0, market_value=sgov_w * equity, avg_entry_price=100.0, unrealized_pnl=0.0),
                        "SPY": BrokerPosition(symbol="SPY", quantity=50.0, market_value=0.25 * equity, avg_entry_price=500.0, unrealized_pnl=0.0),
                    },
                    internal_weights=bad_weights,
                    gross_exposure=sgov_w + 0.25,
                    net_exposure=sgov_w + 0.25,
                    realized_pnl=0.0,
                    unrealized_pnl=0.0,
                )
                bad_metrics = ex.build_risk_metrics(bad_snap, [], now=now + timedelta(minutes=3))
                bad_decision = rm.evaluate(bad_metrics)
                assert bad_decision.state == RiskState.REDUCE_RISK
        finally:
            config.SWEEP_ENABLED = old_enabled
            config.SWEEP_SYMBOL = old_sym

    def test_sgov_is_NOT_excluded_when_sweep_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Fail-closed: when SWEEP_ENABLED=False, SGOV counts as a normal position subject to limits."""
        from src.guardrails import RiskState
        from src.portfolio_manager import BrokerPosition, PortfolioSnapshot

        monkeypatch.setattr(config, "SWEEP_ENABLED", False)
        monkeypatch.setattr(config, "SWEEP_SYMBOL", "SGOV")

        ex, rm = self._make_executor_and_machine(tmp_path, equity=100_000.0)
        now = datetime(2026, 12, 11, 15, 30, tzinfo=timezone.utc)
        snap = PortfolioSnapshot(
            as_of=now,
            equity=100_000.0,
            cash=20_000.0,
            positions={"SGOV": BrokerPosition(symbol="SGOV", quantity=800.0, market_value=80_000.0, avg_entry_price=100.0, unrealized_pnl=0.0)},
            internal_weights={"SGOV": 0.80},
            gross_exposure=0.80,
            net_exposure=0.80,
            realized_pnl=0.0,
            unrealized_pnl=0.0,
        )
        metrics = ex.build_risk_metrics(snap, [], now=now)
        decision = rm.evaluate(metrics)
        assert metrics.largest_symbol_weight == pytest.approx(0.80, abs=1e-9)
        assert decision.state == RiskState.REDUCE_RISK


# ---------------------------------------------------------------------------
# CLASS-2: Watchdog broker-truth / market-data freshness & cadence invariants
# ---------------------------------------------------------------------------


class TestClass2WatchdogLivenessAndCadence:
    def test_repro_watchdog_false_stale_broker_truth_when_healthy_idle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Reproduces live 2026-12-11 15:50-16:05 failure: active bot with 0 fills triggers stale_broker_truth."""
        import ops.watchdog as wd

        monkeypatch.setattr(wd, "read_service_active", lambda unit=wd.DEFAULT_UNIT, **kw: (True, "active"))

        models = tmp_path / "models"
        fs_dir = tmp_path / "data" / "feature_store"
        models.mkdir(parents=True)
        fs_dir.mkdir(parents=True)

        now = datetime(2026, 12, 11, 16, 5, 0, tzinfo=timezone.utc)
        old_ts = (now - timedelta(minutes=45)).timestamp()
        fresh_ts = (now - timedelta(seconds=30)).timestamp()

        # Mutation-only files untouched for 45 minutes (0 new fills!).
        ps = models / "portfolio_state.json"
        ps.write_text(json.dumps({"fifo": {"XLE": [[50.0, 58.9]]}}), encoding="utf-8")
        os.utime(ps, (old_ts, old_ts))

        ledger = models / "account_ledger.paper-test.db"
        ledger.write_bytes(b"")
        os.utime(ledger, (old_ts, old_ts))

        records = fs_dir / "records.jsonl"
        records.write_text("{}\n", encoding="utf-8")
        os.utime(records, (old_ts, old_ts))

        # Live broker-truth heartbeat & market snapshot written 30s ago by healthy pass.
        hb = models / "broker_truth_heartbeat.json"
        hb.write_text(
            json.dumps(
                {
                    "updated_at": (now - timedelta(seconds=30)).isoformat(),
                    "broker_available": True,
                    "equity": 99347.18,
                    "positions": 7,
                    "api_error_rate": 0.0,
                }
            ),
            encoding="utf-8",
        )
        os.utime(hb, (fresh_ts, fresh_ts))

        snap = models / "live_market_snapshot.json"
        snap.write_text(
            json.dumps(
                {
                    "updated_at": (now - timedelta(seconds=30)).isoformat(),
                    "symbol_count": 18,
                    "fresh_count": 18,
                }
            ),
            encoding="utf-8",
        )
        os.utime(snap, (fresh_ts, fresh_ts))

        verdict = wd.evaluate_bot_health(repo_root=tmp_path, now=now)
        assert verdict.healthy is True, f"False alarm on healthy idle bot: {verdict}"
        assert verdict.exit_code == 0
        assert "stale_broker_truth" not in verdict.reasons
        assert "stale_market_data" not in verdict.reasons

    def test_watchdog_still_fails_closed_on_degraded_or_stale_or_future_heartbeat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Fail-closed proof: broker_available=False, stale, corrupt, or future heartbeat MUST fail."""
        import ops.watchdog as wd

        monkeypatch.setattr(wd, "read_service_active", lambda unit=wd.DEFAULT_UNIT, **kw: (True, "active"))

        models = tmp_path / "models"
        fs_dir = tmp_path / "data" / "feature_store"
        models.mkdir(parents=True)
        fs_dir.mkdir(parents=True)

        now = datetime(2026, 12, 11, 16, 5, 0, tzinfo=timezone.utc)
        old_ts = (now - timedelta(minutes=45)).timestamp()

        ps = models / "portfolio_state.json"
        ps.write_text(json.dumps({"fifo": {"XLE": [[50.0, 58.9]]}}), encoding="utf-8")
        os.utime(ps, (old_ts, old_ts))

        records = fs_dir / "records.jsonl"
        records.write_text("{}\n", encoding="utf-8")

        hb = models / "broker_truth_heartbeat.json"

        # Case 1: broker_available=False must NEVER satisfy broker_truth freshness.
        hb.write_text(
            json.dumps({"updated_at": (now - timedelta(seconds=5)).isoformat(), "broker_available": False}),
            encoding="utf-8",
        )
        v1 = wd.evaluate_bot_health(repo_root=tmp_path, now=now)
        assert v1.exit_code == 2 and "stale_broker_truth" in v1.reasons

        # Case 2: future timestamp (clock skew / tampering) must fail closed.
        hb.write_text(
            json.dumps({"updated_at": (now + timedelta(minutes=10)).isoformat(), "broker_available": True}),
            encoding="utf-8",
        )
        v2 = wd.evaluate_bot_health(repo_root=tmp_path, now=now)
        assert v2.exit_code == 2 and "stale_broker_truth" in v2.reasons

        # Case 3: corrupt JSON must fail closed.
        hb.write_text("{corrupt", encoding="utf-8")
        v3 = wd.evaluate_bot_health(repo_root=tmp_path, now=now)
        assert v3.exit_code == 2 and "stale_broker_truth" in v3.reasons

    def test_repro_account_sync_zero_new_activities_updates_ledger_sync_heartbeat(
        self, tmp_path: Path
    ):
        """Clean 0-insert broker sync must persist last_synced_at and advance ledger mtime."""
        from src.account_sync import AccountActivitySync
        from src.accounting import AccountScope, AccountingLedger

        db_path = tmp_path / "account_ledger.paper-test.db"
        scope = AccountScope(mode="paper", account_id="acct-1")
        t0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        ledger = AccountingLedger(
            db_path,
            account_scope=scope,
            opening_cash=100_000.0,
            start_at=t0,
            empty_start_confirmed=True,
        )
        activity = {
            "id": "act-1",
            "activity_type": "FILL",
            "symbol": "XLE",
            "side": "buy",
            "qty": "10",
            "price": "58.90",
            "transaction_time": "2026-12-11T15:00:00Z",
        }
        ledger.ingest_activities([activity])

        # Backdate DB mtime by 45 minutes to simulate quiet period.
        stale_epoch = (datetime.now(timezone.utc) - timedelta(minutes=45)).timestamp()
        os.utime(db_path, (stale_epoch, stale_epoch))
        before_mtime = db_path.stat().st_mtime

        class _FakeClient:
            def get_account(self):
                return SimpleNamespace(id="acct-1")

            def get(self, endpoint, data=None):
                return [activity]  # 0 new inserts, 1 duplicate

        sync = AccountActivitySync(
            client=_FakeClient(),
            paper=True,
            ledger=ledger,
            min_delay_seconds=0.0,
            attach_references=False,
        )
        res = sync.sync_once()
        assert res.complete is True
        assert res.inserted == 0
        assert res.duplicates == 1

        synced_at = ledger.last_synced_at()
        assert synced_at is not None, "AccountingLedger did not persist last_synced_at on 0-insert sync!"
        assert (datetime.now(timezone.utc) - synced_at).total_seconds() < 30.0
        assert db_path.stat().st_mtime > before_mtime, "DB mtime did not advance on clean sync!"
        ledger.close()

    def test_repro_watchdog_detect_positions_open_picks_newest_file_not_stale_legacy(
        self, tmp_path: Path
    ):
        """Reproduces live issue: 6-day-old inventory_state.json masked live portfolio_state.json."""
        from ops.watchdog import detect_positions_open

        inv = tmp_path / "inventory_state.json"
        ps = tmp_path / "portfolio_state.json"

        inv.write_text(json.dumps({"AAPL": [[10.0, 200.0]]}), encoding="utf-8")
        ps.write_text(json.dumps({"fifo": {"AAPL": []}}), encoding="utf-8")

        now_ts = datetime.now(timezone.utc).timestamp()
        old_ts = now_ts - 6 * 86400
        os.utime(inv, (old_ts, old_ts))
        os.utime(ps, (now_ts, now_ts))

        opened, src = detect_positions_open([inv, ps])
        assert src == "portfolio_state.json", f"Watchdog read stale legacy file {src!r} instead of newest!"
        assert opened is False

    def test_cadence_intervals_have_strict_safety_margin_below_watchdog_ceilings(self):
        """Periodic writers must run strictly faster than watchdog staleness thresholds (no 900 == 900 race)."""
        import ops.watchdog as wd
        from src.tactical_executor import TacticalExecutor

        assert config.ACCOUNT_SYNC_INTERVAL_SECONDS <= wd.BROKER_MAX_AGE - 180.0, (
            f"ACCOUNT_SYNC_INTERVAL_SECONDS={config.ACCOUNT_SYNC_INTERVAL_SECONDS} has insufficient margin "
            f"under BROKER_MAX_AGE={wd.BROKER_MAX_AGE}"
        )
        sig = inspect.signature(TacticalExecutor.__init__)
        persist_default = float(sig.parameters["store_persist_interval_seconds"].default)
        assert persist_default <= wd.DATA_MAX_AGE - 180.0, (
            f"store_persist_interval_seconds={persist_default} has insufficient margin "
            f"under DATA_MAX_AGE={wd.DATA_MAX_AGE}"
        )


# ---------------------------------------------------------------------------
# CLASS-3: SEC Rule 612 penny tick quantization & RFC-8259 strict JSON
# ---------------------------------------------------------------------------


class TestClass3TickQuantizationAndStrictJson:
    def test_repro_edge_shape_quantizes_us_equity_limit_prices_per_sec_rule_612(self):
        """Reproduces live sub-penny limit_price_buy=58.898218 / 349.934999 in src/edge.py."""
        from src.edge import evaluate_net_edge, shape_limit_prices_and_costs

        for sym, bid, ask in [("XLE", 58.90, 58.92), ("UNH", 342.04, 357.97), ("PENNY", 0.4512, 0.4520)]:
            shape = shape_limit_prices_and_costs(bid=bid, ask=ask, symbol=sym, urgency=0.0)
            for name in (
                "passive_limit_price_buy",
                "marketable_limit_price_buy",
                "passive_limit_price_sell",
                "marketable_limit_price_sell",
                "limit_price_buy",
                "limit_price_sell",
            ):
                val = getattr(shape, name)
                assert val is not None
                _assert_sec_rule_612_tick(val, f"{sym}.{name}")

            bd = evaluate_net_edge(
                expected_return=0.02,
                horizon_days=21,
                reference_price=(bid + ask) / 2.0,
                bid=bid,
                ask=ask,
                atr_bps=0.0,
                urgency=0.0,
                symbol=sym,
                quote_age_seconds=5.0,
                direction=1.0,
            )
            assert bd.limit_price_buy is not None and bd.limit_price_sell is not None
            _assert_sec_rule_612_tick(bd.limit_price_buy, f"{sym}.bd.buy")
            _assert_sec_rule_612_tick(bd.limit_price_sell, f"{sym}.bd.sell")

    @given(
        bid=st.floats(min_value=1.05, max_value=2000.0, allow_nan=False, allow_infinity=False),
        spread_pct=st.floats(min_value=0.0001, max_value=0.02, allow_nan=False, allow_infinity=False),
        urgency=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=50, deadline=None)
    def test_property_all_us_equity_edge_limits_obey_sec_rule_612_and_conservative_direction(
        self, bid: float, spread_pct: float, urgency: float
    ):
        from src.edge import shape_limit_prices_and_costs

        bid_c = round(bid, 2)
        ask_c = round(bid_c * (1.0 + spread_pct), 2)
        if ask_c < bid_c:
            ask_c = bid_c
        shape = shape_limit_prices_and_costs(bid=bid_c, ask=ask_c, symbol="SPY", urgency=urgency)
        assert shape.limit_price_buy is not None and shape.limit_price_sell is not None
        _assert_sec_rule_612_tick(shape.limit_price_buy, "SPY.limit_price_buy")
        _assert_sec_rule_612_tick(shape.limit_price_sell, "SPY.limit_price_sell")
        assert shape.limit_price_buy <= ask_c + 1e-9
        assert shape.limit_price_sell >= bid_c - 1e-9

    def test_repro_edge_breakdown_log_emits_strict_rfc8259_json_no_nan(
        self, capsys: pytest.CaptureFixture[str]
    ):
        """Reproduces live 2026-12-11 15:57 log: breakdown_json contained invalid literal NaN."""
        from src.edge import evaluate_net_edge
        from src.tactical_executor import TacticalExecutor

        bd = evaluate_net_edge(
            expected_return=None,
            horizon_days=0,
            reference_price=342.35,
            bid=342.04,
            ask=357.97,
            atr_bps=0.0,
            urgency=1.0,
            symbol="UNH",
            quote_age_seconds=10.0,
            direction=-1.0,
            reduce_only=True,
        )
        ex = object.__new__(TacticalExecutor)
        ex._log_edge_breakdown("UNH", "quote", bd)
        out = capsys.readouterr().out
        assert "breakdown_json=" in out
        raw_json = out.split("breakdown_json=", 1)[1].strip()
        parsed = _strict_json_loads(raw_json)
        assert parsed["symbol"] == "UNH"
        assert parsed["expected_return_bps"] is None
        assert parsed["net_edge_bps"] is None

    def test_repro_dashboard_html_handles_non_finite_snapshot_values_without_crashing(self):
        """dashboard_v16.py must sanitize NaN/Inf instead of crashing with ValueError."""
        from dashboard_v16 import build_command_center_html

        snap = {
            "generated_at": "2026-12-11T16:00:00+00:00",
            "verdict": "NOMINAL",
            "alerts": [],
            "account": {"equity": 99350.0, "mtm_pct": float("nan"), "dd_pct": float("-inf")},
        }
        html = build_command_center_html(snap)
        assert "<!DOCTYPE html>" in html
        assert ": NaN" not in html and ": Infinity" not in html and ": -Infinity" not in html

    def test_crypto_limit_prices_retain_subcent_precision_while_equities_quantize(self):
        """SEC Rule 612 applies to US equities without truncating crypto tick precision."""
        from src.edge import shape_limit_prices_and_costs
        from src.primitives import quantize_equity_limit_price

        assert quantize_equity_limit_price(58.898218, "buy", symbol="XLE") == 58.89
        assert quantize_equity_limit_price(58.921782, "sell", symbol="XLE") == 58.93
        assert quantize_equity_limit_price(0.45129, "buy", symbol="PENNY") == 0.4512
        assert quantize_equity_limit_price(0.45121, "sell", symbol="PENNY") == 0.4513
        assert quantize_equity_limit_price(0.00123456, "buy", symbol="DOGE/USD") == 0.00123456

        crypto_shape = shape_limit_prices_and_costs(
            bid=0.001234, ask=0.001236, symbol="DOGE/USD", urgency=0.0
        )
        assert crypto_shape.limit_price_buy is not None and crypto_shape.limit_price_buy > 0.0
        assert crypto_shape.limit_price_buy != 0.01

    def test_executor_emit_pass_telemetry_writes_heartbeat_only_when_broker_available(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """End-to-end proof: healthy pass writes broker_truth_heartbeat.json; degraded pass does NOT."""
        import ops.watchdog as wd
        from src.guardrails import RiskState
        from src.tactical_executor import TacticalExecutor

        monkeypatch.setattr(wd, "read_service_active", lambda unit=wd.DEFAULT_UNIT, **kw: (True, "active"))

        models = tmp_path / "models"
        fs_dir = tmp_path / "data" / "feature_store"
        models.mkdir(parents=True)
        fs_dir.mkdir(parents=True)

        now = datetime(2026, 12, 11, 16, 15, 0, tzinfo=timezone.utc)
        old_ts = (now - timedelta(minutes=45)).timestamp()
        ps = models / "portfolio_state.json"
        ps.write_text(json.dumps({"fifo": {"XLE": [[50.0, 58.9]]}}), encoding="utf-8")
        os.utime(ps, (old_ts, old_ts))
        records = fs_dir / "records.jsonl"
        records.write_text("{}\n", encoding="utf-8")

        hb_path = models / "broker_truth_heartbeat.json"
        ex = object.__new__(TacticalExecutor)
        ex.broker_heartbeat_path = str(hb_path)
        ex._equity_market_open = lambda _now: True  # type: ignore[method-assign]
        ex._to_utc = lambda dt: dt  # type: ignore[method-assign]

        # 1) Degraded pass must NOT create heartbeat -> watchdog MUST fail closed!
        ex._emit_pass_telemetry(
            snapshot=SimpleNamespace(positions={"XLE": object()}),
            metrics=SimpleNamespace(
                broker_available=False, equity=99350.0, api_error_rate=1.0, data_staleness_seconds=0
            ),
            risk_decision=SimpleNamespace(state=RiskState.NORMAL),
            submitted=[],
            now=now,
        )
        assert not hb_path.exists()
        v_bad = wd.evaluate_bot_health(repo_root=tmp_path, now=now)
        assert v_bad.exit_code == 2 and "stale_broker_truth" in v_bad.reasons

        # 2) Healthy pass writes atomic verified heartbeat -> watchdog MUST pass!
        ex._emit_pass_telemetry(
            snapshot=SimpleNamespace(positions={"XLE": object()}),
            metrics=SimpleNamespace(
                broker_available=True, equity=99350.0, api_error_rate=0.0, data_staleness_seconds=0
            ),
            risk_decision=SimpleNamespace(state=RiskState.NORMAL),
            submitted=[],
            now=now,
        )
        assert hb_path.exists()
        v_ok = wd.evaluate_bot_health(repo_root=tmp_path, now=now)
        assert v_ok.healthy is True and v_ok.exit_code == 0

    def test_portfolio_snapshot_risk_properties_exclude_treasury_sweep(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """PortfolioSnapshot risk_* properties exclude SGOV while preserving full positions."""
        from src.portfolio_manager import BrokerPosition, PortfolioSnapshot

        monkeypatch.setattr(config, "SWEEP_ENABLED", True)
        monkeypatch.setattr(config, "SWEEP_SYMBOL", "SGOV")
        now = datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc)
        snap = PortfolioSnapshot(
            as_of=now,
            equity=100_000.0,
            cash=15_000.0,
            positions={
                "SGOV": BrokerPosition("SGOV", 800.0, 80_000.0, 100.0, 0.0),
                "XLE": BrokerPosition("XLE", 80.0, 5_000.0, 62.5, 0.0),
            },
            internal_weights={"SGOV": 0.80, "XLE": 0.05},
            gross_exposure=0.85,
            net_exposure=0.85,
            realized_pnl=0.0,
            unrealized_pnl=0.0,
        )
        assert "SGOV" in snap.positions
        assert snap.risk_gross_exposure == pytest.approx(0.05)
        assert snap.risk_net_exposure == pytest.approx(0.05)
        assert snap.risk_largest_symbol_weight == pytest.approx(0.05)

