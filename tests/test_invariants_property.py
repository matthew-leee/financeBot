"""Property-based & formal invariant test suite for financeBot.

Every test in this file encodes a domain invariant that MUST hold for a
trustworthy algorithmic trading system — and every one of these properties
corresponds directly to a real bug discovered in the baseline codebase
(commit ``1765476``).

Run on ``baseline``: ALL tests FAIL with genuine assertion/overflow/math errors
(zero signature/import errors), proving each bug exists.
Run on the revamped codebase: ALL tests MUST PASS.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

FINITE_POS_PRICE = st.floats(
    min_value=0.01, max_value=100_000.0, allow_nan=False, allow_infinity=False
)
NON_FINITE = st.sampled_from([float("nan"), float("inf"), float("-inf")])


def _make_intel_event(
    *,
    event_id: str,
    source: str,
    entity_ids: tuple[str, ...],
    title: str,
    url: str,
    ts: datetime,
    raw: dict,
):
    from src.intel.models import IntelEvent, compute_content_hash, compute_event_id

    raw_dict = {**raw, "natural_key": event_id}
    return IntelEvent(
        event_id=compute_event_id(source, event_id, ts),
        source=source,
        source_version="1",
        event_time=ts,
        available_at=ts,
        retrieved_at=ts,
        entity_ids=entity_ids,
        title=title,
        body="",
        url=url,
        content_hash=compute_content_hash(raw_dict),
        revision_id="1",
        raw=raw_dict,
        ontology_version="1",
        filter_version="4g.1",
    )


# ===========================================================================
# INVARIANT GROUP 1: FIFO & Accounting Conservation / Chronological Causality
# ===========================================================================


class TestAccountingAndFIFOInvariants:
    """INV-1..INV-5: Money conservation, finite lots, chronological replay, PIT cash."""

    @given(bad_qty=NON_FINITE, price=FINITE_POS_PRICE)
    @settings(max_examples=30)
    def test_inv1a_fifo_rejects_non_finite_buy_quantity(self, bad_qty, price):
        """INV-1a: FIFO inventory must never admit NaN/Inf quantities or poison open_qty."""
        from src.fifo import FIFOInventory

        inv = FIFOInventory()
        inv.add_buy("AAPL", 10.0, 100.0)
        try:
            inv.add_buy("AAPL", bad_qty, price)
        except ValueError:
            pass
        assert math.isfinite(inv.open_qty("AAPL"))
        assert inv.open_qty("AAPL") == pytest.approx(10.0)
        assert "AAPL" in inv.positions()

    @given(
        bad_price=st.one_of(
            NON_FINITE,
            st.floats(max_value=0.0, allow_nan=False, allow_infinity=False),
        )
    )
    @settings(max_examples=30)
    def test_inv1b_fifo_rejects_invalid_buy_and_sell_price(self, bad_price):
        """INV-1b: FIFO must reject non-finite or non-positive buy/sell prices."""
        from src.fifo import FIFOInventory

        inv = FIFOInventory()
        inv.add_buy("AAPL", 10.0, 100.0)
        with pytest.raises(ValueError):
            inv.add_buy("AAPL", 5.0, bad_price)
        with pytest.raises(ValueError):
            inv.add_sell("AAPL", 5.0, bad_price)
        assert inv.open_qty("AAPL") == pytest.approx(10.0)

    def test_inv1c_fifo_conservation_no_hidden_sub_micro_lots(self):
        """INV-1c: Any admitted lot must be visible in open_qty() and positions()."""
        from src.fifo import FIFOInventory

        inv = FIFOInventory()
        inv.add_buy("BTC/USD", 1e-7, 50_000.0)
        qty = inv.open_qty("BTC/USD")
        pos = inv.positions()
        if qty == 0.0:
            assert "BTC/USD" not in pos
            assert inv.add_sell("BTC/USD", 1e-7, 60_000.0) == 0.0
        else:
            assert qty > 0.0
            assert "BTC/USD" in pos

    def test_inv2_accounting_chronological_subsecond_replay(self, tmp_path: Path):
        """INV-2: Sub-second timestamps (.000000Z vs .500000Z) must replay chronologically."""
        from src.accounting import AccountScope, AccountingLedger

        db = tmp_path / "acct.db"
        scope = AccountScope(mode="paper", account_id="INV2")
        t0 = datetime(2026, 6, 1, 14, 0, 0, tzinfo=timezone.utc)
        t_buy = datetime(2026, 6, 1, 15, 0, 0, 0, tzinfo=timezone.utc)
        t_sell = datetime(2026, 6, 1, 15, 0, 0, 500_000, tzinfo=timezone.utc)

        ledger = AccountingLedger(
            db,
            account_scope=scope,
            opening_cash=Decimal("10000"),
            start_at=t0,
            empty_start_confirmed=True,
        )
        ledger.ingest_activities(
            [
                {
                    "id": "fill-buy-1",
                    "activity_type": "FILL",
                    "symbol": "AAPL",
                    "side": "buy",
                    "qty": "10",
                    "price": "100",
                    "transaction_time": t_buy.isoformat(),
                },
                {
                    "id": "fill-sell-1",
                    "activity_type": "FILL",
                    "symbol": "AAPL",
                    "side": "sell",
                    "qty": "10",
                    "price": "105",
                    "transaction_time": t_sell.isoformat(),
                },
            ]
        )
        assert list(ledger.unreconciled_activities()) == []
        assert ledger.positions() == {}
        assert ledger.trading_pnl() == Decimal("50")
        assert ledger.balances()["cash"] == Decimal("10050")
        assert ledger.latest_activity_timestamp() == t_sell

    @given(
        buy_price=st.decimals(min_value=Decimal("10"), max_value=Decimal("500"), places=2),
        sell_price=st.decimals(min_value=Decimal("10"), max_value=Decimal("500"), places=2),
        qty=st.decimals(min_value=Decimal("1"), max_value=Decimal("50"), places=2),
    )
    @settings(max_examples=15, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_inv3_accounting_settled_cash_is_point_in_time_causal(
        self, tmp_path: Path, buy_price: Decimal, sell_price: Decimal, qty: Decimal
    ):
        """INV-3: settled_cash(as_of=T) must NEVER include cash flows occurring after T."""
        from src.accounting import AccountScope, AccountingLedger

        db = tmp_path / f"pit_{buy_price}_{sell_price}_{qty}.db"
        scope = AccountScope(mode="paper", account_id="INV3")
        t0 = datetime(2026, 6, 1, 13, 0, 0, tzinfo=timezone.utc)
        t_day1 = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)
        t_day2 = datetime(2026, 6, 2, 15, 0, 0, tzinfo=timezone.utc)
        opening = Decimal("100000")

        ledger = AccountingLedger(
            db,
            account_scope=scope,
            opening_cash=opening,
            start_at=t0,
            empty_start_confirmed=True,
        )
        ledger.ingest_activities(
            [
                {
                    "id": "b1",
                    "activity_type": "FILL",
                    "symbol": "AAPL",
                    "side": "buy",
                    "qty": str(qty),
                    "price": str(buy_price),
                    "transaction_time": t_day1.isoformat(),
                },
                {
                    "id": "s1",
                    "activity_type": "FILL",
                    "symbol": "AAPL",
                    "side": "sell",
                    "qty": str(qty),
                    "price": str(sell_price),
                    "transaction_time": t_day2.isoformat(),
                },
            ]
        )
        expected_day1_cash = opening - qty * buy_price
        assert ledger.settled_cash(as_of=t_day1) == expected_day1_cash

    @pytest.mark.parametrize("equity_ticker", ["BRK-B", "BF-B", "EUSD", "SUSD", "MUSD"])
    def test_inv4_canonical_symbol_never_mangles_equities_into_crypto(self, equity_ticker: str):
        """INV-4: Equity tickers with hyphens or *USD suffix must NOT become crypto '/' pairs."""
        from src.accounting import canonical_symbol

        canon = canonical_symbol(equity_ticker)
        assert "/" not in canon, f"Equity {equity_ticker!r} mangled into crypto pair {canon!r}"

    def test_inv5_cfee_exact_cash_pnl_conservation(self, tmp_path: Path):
        """INV-5: When flat, opening_cash + total_pnl == ending_cash even with CFEE."""
        from src.accounting import AccountScope, AccountingLedger

        db = tmp_path / "cfee.db"
        scope = AccountScope(mode="paper", account_id="INV5")
        t0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 6, 1, 1, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 6, 1, 2, 0, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 6, 1, 3, 0, 0, tzinfo=timezone.utc)

        ledger = AccountingLedger(
            db,
            account_scope=scope,
            opening_cash=Decimal("10000"),
            start_at=t0,
            empty_start_confirmed=True,
        )
        ledger.ingest_activities(
            [
                {
                    "id": "b1",
                    "activity_type": "FILL",
                    "symbol": "BTC/USD",
                    "side": "buy",
                    "qty": "1",
                    "price": "10000",
                    "transaction_time": t1.isoformat(),
                },
                {
                    "id": "cf1",
                    "activity_type": "CFEE",
                    "symbol": "BTC/USD",
                    "qty": "0.01",
                    "price": "12000",
                    "transaction_time": t2.isoformat(),
                },
                {
                    "id": "s1",
                    "activity_type": "FILL",
                    "symbol": "BTC/USD",
                    "side": "sell",
                    "qty": "0.99",
                    "price": "12000",
                    "transaction_time": t3.isoformat(),
                },
            ]
        )
        assert ledger.positions() == {}
        ending_cash = ledger.balances()["cash"]
        total_pnl = ledger.total_pnl()
        assert Decimal("10000") + total_pnl == ending_cash


# ===========================================================================
# INVARIANT GROUP 2: Risk Guardrails & State Machine Monotonicity / Finiteness
# ===========================================================================


class TestRiskGuardrailInvariants:
    """INV-6..INV-10: Finiteness, monotonicity, no side-flips, clean cooldown."""

    @given(
        desired=st.one_of(FINITE_POS_PRICE, NON_FINITE),
        price=st.one_of(FINITE_POS_PRICE, NON_FINITE),
        cap=st.one_of(FINITE_POS_PRICE, NON_FINITE),
    )
    @settings(max_examples=80)
    def test_inv6_clamp_position_size_total_and_bounded(self, desired, price, cap):
        """INV-6: clamp_position_size must NEVER crash, return NaN/Inf, or exceed cap."""
        from src.guardrails import clamp_position_size

        qty = clamp_position_size(desired, price, max_notional=cap)
        assert isinstance(qty, float)
        assert math.isfinite(qty)
        assert qty >= 0.0
        if not (math.isfinite(desired) and math.isfinite(price) and math.isfinite(cap)):
            assert qty == 0.0
        else:
            assert qty * price <= min(desired, cap) + 1e-6

    @given(extra_stale=st.integers(min_value=901, max_value=100_000))
    @settings(max_examples=30)
    def test_inv7_risk_state_escalation_is_monotonic(self, extra_stale: int):
        """INV-7: Adding a second risk violation (e.g. stale data) must NEVER downgrade RiskState."""
        from src.guardrails import RiskLimits, RiskMetrics, RiskStateMachine, _severity_index

        now = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)
        rsm = RiskStateMachine(limits=RiskLimits.from_config())

        base_a = RiskMetrics(
            as_of=now,
            equity=0.0,
            high_watermark_equity=1000.0,
            rolling_24h_pnl=None,
            drawdown=-0.01,
            gross_exposure=0.2,
            net_exposure=0.2,
            largest_symbol_weight=0.1,
            data_staleness_seconds=10,
            major_reconciliation_breaks=0,
            open_order_count=0,
            api_error_rate=0.0,
            model_artifacts_valid=True,
            broker_available=True,
            positions_open=True,
        )
        worse_a = RiskMetrics(**{**base_a.__dict__, "data_staleness_seconds": extra_stale})
        s_base, _ = rsm._required_state(base_a)
        s_worse, _ = rsm._required_state(worse_a)
        assert _severity_index(s_worse) >= _severity_index(s_base), (
            f"Adding staleness={extra_stale}s DOWNGRADED {s_base} -> {s_worse}"
        )

        base_b = RiskMetrics(
            as_of=now,
            equity=940.0,
            high_watermark_equity=1000.0,
            rolling_24h_pnl=-5.0,
            drawdown=-0.06,
            gross_exposure=1.80,
            net_exposure=0.2,
            largest_symbol_weight=0.50,
            data_staleness_seconds=10,
            major_reconciliation_breaks=0,
            open_order_count=0,
            api_error_rate=0.0,
            model_artifacts_valid=True,
            broker_available=True,
            positions_open=True,
        )
        worse_b = RiskMetrics(**{**base_b.__dict__, "data_staleness_seconds": extra_stale})
        sb_base, _ = rsm._required_state(base_b)
        sb_worse, _ = rsm._required_state(worse_b)
        assert _severity_index(sb_worse) >= _severity_index(sb_base), (
            f"Adding staleness={extra_stale}s DOWNGRADED {sb_base} -> {sb_worse}"
        )

    @pytest.mark.parametrize(
        "field",
        ["drawdown", "gross_exposure", "net_exposure", "largest_symbol_weight"],
    )
    def test_inv8_nan_risk_metrics_never_evaluate_normal(self, field: str):
        """INV-8: NaN in any numeric risk metric must fail closed, never NORMAL."""
        from src.guardrails import RiskLimits, RiskMetrics, RiskState, RiskStateMachine

        now = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)
        kwargs = dict(
            as_of=now,
            equity=1000.0,
            high_watermark_equity=1000.0,
            rolling_24h_pnl=0.0,
            drawdown=0.0,
            gross_exposure=0.1,
            net_exposure=0.1,
            largest_symbol_weight=0.1,
            data_staleness_seconds=5,
            major_reconciliation_breaks=0,
            open_order_count=0,
            api_error_rate=0.0,
            model_artifacts_valid=True,
            broker_available=True,
        )
        kwargs[field] = float("nan")
        rsm = RiskStateMachine(limits=RiskLimits.from_config())
        state, _ = rsm._required_state(RiskMetrics(**kwargs))
        assert state != RiskState.NORMAL, f"NaN in {field!r} silently passed as NORMAL!"

    @given(
        current_w=st.floats(min_value=0.01, max_value=0.5, allow_nan=False, allow_infinity=False),
        flip_w=st.floats(min_value=-0.5, max_value=-0.001, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=40)
    def test_inv9_no_side_flips_or_nan_allowed_under_restricted_risk_states(
        self, current_w: float, flip_w: float
    ):
        """INV-9: Under FREEZE_NEW_ENTRIES or REDUCE_RISK, flipping long->short or NaN target is forbidden."""
        from src.guardrails import RiskLimits, RiskState, RiskStateMachine

        rsm = RiskStateMachine(limits=RiskLimits.from_config())
        for state in (RiskState.FREEZE_NEW_ENTRIES, RiskState.REDUCE_RISK, RiskState.LIQUIDATE_ONLY):
            assert not rsm.is_order_allowed(
                state=state,
                current_weight=current_w,
                target_weight_after=flip_w,
                side="sell",
                reduce_only=True,
            ), f"Side-flip {current_w} -> {flip_w} allowed in {state}"
            assert not rsm.is_order_allowed(
                state=state,
                current_weight=0.0,
                target_weight_after=float("nan"),
                side="buy",
                reduce_only=False,
            ), f"NaN target weight allowed in {state}"

    def test_inv10_cooldown_measures_clean_duration_not_breach_onset(self):
        """INV-10: Recovery requires a full cooldown AFTER the breach clears, not from breach onset."""
        from src.guardrails import RiskLimits, RiskMetrics, RiskState, RiskStateMachine

        t0 = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)
        limits = RiskLimits.from_config()
        cooldown = limits.cooldown
        rsm = RiskStateMachine(limits=limits)

        def _metrics(ts: datetime, stale: int) -> RiskMetrics:
            return RiskMetrics(
                as_of=ts,
                equity=1000.0,
                high_watermark_equity=1000.0,
                rolling_24h_pnl=0.0,
                drawdown=0.0,
                gross_exposure=0.1,
                net_exposure=0.1,
                largest_symbol_weight=0.1,
                data_staleness_seconds=stale,
                major_reconciliation_breaks=0,
                open_order_count=0,
                api_error_rate=0.0,
                model_artifacts_valid=True,
                broker_available=True,
            )

        d1 = rsm.evaluate(_metrics(t0, stale=2000))
        assert d1.state == RiskState.FREEZE_NEW_ENTRIES
        d2 = rsm.evaluate(_metrics(t0 + cooldown - timedelta(seconds=1), stale=2000))
        assert d2.state == RiskState.FREEZE_NEW_ENTRIES
        d3 = rsm.evaluate(_metrics(t0 + cooldown + timedelta(seconds=1), stale=5))
        assert d3.state == RiskState.FREEZE_NEW_ENTRIES, (
            "Recovered to NORMAL after 2s of clean data because cooldown counted breach duration!"
        )


# ===========================================================================
# INVARIANT GROUP 3: Portfolio Manager & Treasury Sweep Conservation
# ===========================================================================


class TestPortfolioAndSweepInvariants:
    """INV-11..INV-13: Reservation conservation on partial fills, crypto reduce_only, SGOV T+1."""

    def test_inv11_partial_buy_fill_retains_unfilled_reservation(self, tmp_path: Path):
        """INV-11: Partial fill of 1/10 shares must retain 9/10 of the buy reservation."""
        from src.portfolio_manager import BrokerFill, PortfolioManager

        class FakeBroker:
            def __init__(self):
                self._orders = []
                self._fills = []
                self._cash = 1000.0

            def get_equity(self):
                return 1000.0

            def get_cash(self):
                return self._cash

            def get_withdrawable_cash(self):
                return self._cash

            def get_all_positions(self):
                return []

            def list_open_orders(self):
                return list(self._orders)

            def submit_order_intent(self, intent, client_order_id):
                oid = f"brk-{len(self._orders) + 1}"
                self._orders.append(
                    {
                        "id": oid,
                        "client_order_id": client_order_id,
                        "symbol": intent["symbol"],
                        "side": intent["side"],
                        "qty": intent["quantity"],
                        "filled_qty": 0.0,
                        "limit_price": intent["limit_price"],
                        "status": "open",
                    }
                )
                return oid

            def list_recent_fills(self, since=None):
                return list(self._fills)

        broker = FakeBroker()
        pm = PortfolioManager(
            broker=broker,
            state_path=str(tmp_path / "pm.json"),
            orders_log_path=str(tmp_path / "orders.csv"),
            fills_log_path=str(tmp_path / "fills.csv"),
            trades_log_path=str(tmp_path / "trades.csv"),
        )
        oid = pm.submit_order_intent(
            {
                "symbol": "AAPL",
                "side": "buy",
                "quantity": 10.0,
                "order_style": "limit",
                "limit_price": 100.0,
                "reduce_only": False,
                "reason": "test",
            }
        )
        assert oid is not None
        assert pm.pending_buy_notional_total() == pytest.approx(1000.0)

        broker._cash = 900.0
        broker._orders[0]["filled_qty"] = 1.0
        broker._fills.append(
            BrokerFill(
                fill_id="f1",
                order_id=oid,
                symbol="AAPL",
                side="buy",
                filled_qty=1.0,
                filled_price=100.0,
                filled_at=datetime(2026, 6, 1, 15, 1, 0, tzinfo=timezone.utc),
                fees=0.0,
            )
        )
        pm.poll_and_apply_fills()
        assert pm.pending_buy_notional_total() >= 899.0, (
            f"Partial fill wiped remaining $900 buy reservation! Remaining={pm.pending_buy_notional_total()}"
        )

    def test_inv12_portfolio_manager_rejects_nan_qty_and_canonicalizes_crypto_reduce_only(
        self, tmp_path: Path
    ):
        """INV-12: NaN qty must be rejected; reduce_only on 'BTCUSD' must find held 'BTC/USD'."""
        from src.portfolio_manager import BrokerPosition, PortfolioManager

        class FakeBroker:
            def __init__(self):
                self.submitted = []

            def get_all_positions(self):
                return [
                    BrokerPosition(
                        symbol="BTC/USD",
                        quantity=0.5,
                        market_value=25_000.0,
                        avg_entry_price=50_000.0,
                        unrealized_pnl=0.0,
                    )
                ]

            def list_open_orders(self):
                return []

            def submit_order_intent(self, intent, client_order_id):
                self.submitted.append((intent["symbol"], intent["side"], intent["quantity"]))
                return "brk-1"

        broker = FakeBroker()
        pm = PortfolioManager(
            broker=broker,
            state_path=str(tmp_path / "pm.json"),
            orders_log_path=str(tmp_path / "orders.csv"),
            fills_log_path=str(tmp_path / "fills.csv"),
            trades_log_path=str(tmp_path / "trades.csv"),
        )
        assert (
            pm.submit_order_intent(
                {
                    "symbol": "BTC/USD",
                    "side": "sell",
                    "quantity": float("nan"),
                    "order_style": "market",
                    "reduce_only": True,
                }
            )
            is None
        )
        assert broker.submitted == []

        oid = pm.submit_order_intent(
            {
                "symbol": "BTCUSD",
                "side": "sell",
                "quantity": 0.25,
                "order_style": "market",
                "reduce_only": True,
            }
        )
        assert oid is not None, "reduce_only sell for 'BTCUSD' wrongly dropped as flat!"

    def test_inv13_treasury_sweep_unsettled_proceeds_never_trigger_sell_and_is_pure(self):
        """INV-13: Unsettled T+1 proceeds must NEVER trigger SGOV liquidation; plan_sweep is pure."""
        import config
        from src.treasury_sweep import plan_sweep

        cfg = SimpleNamespace(
            SWEEP_ENABLED=True,
            SWEEP_SYMBOL="SGOV",
            SWEEP_CASH_BUFFER_USD=500.0,
            SWEEP_CASH_BUFFER_PCT=0.05,
            SWEEP_MIN_ORDER_USD=200.0,
            SWEEP_MAX_ALLOCATION_PCT=0.80,
            SWEEP_HYSTERESIS_USD=50.0,
            SWEEP_MARKET_OPEN_BUFFER_MINUTES=5,
            SWEEP_MARKET_CLOSE_BUFFER_MINUTES=5,
            MAX_DATA_STALENESS_SECONDS=900,
            MAX_SPREAD_BPS=25.0,
            PASSIVE_OFFSET_BPS=2.0,
            URGENCY_MARKETABLE_THRESHOLD=0.65,
            MARKETABLE_MAX_SPREAD_BPS=10.0,
            EQUITY_COMMISSION_BPS=0.0,
            CRYPTO_COMMISSION_BPS=25.0,
            SLIPPAGE_MIN_BPS=2.0,
            SLIPPAGE_ATR_COEFF=0.05,
            TRADE_SAFETY_MARGIN_BPS=5.0,
            DEFAULT_VENUE_FEE_BPS=0.0,
            AI_COST_PER_DECISION_USD=0.0,
            MIN_TRADE_EDGE_BPS=15.0,
            CRYPTO_SYMBOLS=config.CRYPTO_SYMBOLS,
        )
        now = datetime(2026, 6, 2, 15, 0, 0, tzinfo=timezone.utc)
        plan = plan_sweep(
            settled_cash=200.0,
            unsettled_proceeds=800.0,
            sgov_position_value=5_000.0,
            sgov_position_qty=50,
            open_order_notional=0.0,
            equity=10_000.0,
            market_open=True,
            sgov_price=100.01,
            sgov_bid=100.00,
            sgov_ask=100.02,
            quote_age_seconds=5.0,
            now=now,
            config=cfg,
        )
        assert plan.action != "sell", (
            f"Unsettled proceeds triggered SGOV liquidation death spiral: {plan}"
        )

        # Purity: identical calls must produce identical plans (no hidden global mutation)
        p1 = plan_sweep(
            settled_cash=5_000.0,
            unsettled_proceeds=0.0,
            sgov_position_value=0.0,
            sgov_position_qty=0,
            open_order_notional=0.0,
            equity=10_000.0,
            market_open=True,
            sgov_price=100.01,
            sgov_bid=100.00,
            sgov_ask=100.02,
            quote_age_seconds=5.0,
            now=now,
            config=cfg,
        )
        p2 = plan_sweep(
            settled_cash=5_000.0,
            unsettled_proceeds=0.0,
            sgov_position_value=0.0,
            sgov_position_qty=0,
            open_order_notional=0.0,
            equity=10_000.0,
            market_open=True,
            sgov_price=100.01,
            sgov_bid=100.00,
            sgov_ask=100.02,
            quote_age_seconds=5.0,
            now=now,
            config=cfg,
        )
        assert p1.action == p2.action == "buy", f"plan_sweep mutated global state: p1={p1.action}, p2={p2.action}"
        assert p1.quantity == p2.quantity


# ===========================================================================
# INVARIANT GROUP 4: Strategy, Edge Gate, Covariance, Validation & Capital Router
# ===========================================================================


class TestStrategyAndMathInvariants:
    """INV-14..INV-19: Edge gate, router, RSI, covariance alignment, G8 validation."""

    def test_inv14_edge_gate_rejects_nan_urgency_and_nan_direction(self):
        """INV-14: NaN urgency must never produce a marketable order; NaN direction must fail closed."""
        from src.edge import evaluate_net_edge

        b1 = evaluate_net_edge(
            expected_return=0.05,
            horizon_days=5,
            reference_price=100.0,
            bid=99.99,
            ask=100.01,
            atr_bps=20.0,
            urgency=float("nan"),
            symbol="AAPL",
            quote_age_seconds=1.0,
            direction=1.0,
        )
        assert "marketable_limit" not in b1.reasons, "NaN urgency flipped order to marketable_limit!"

        b2 = evaluate_net_edge(
            expected_return=0.05,
            horizon_days=5,
            reference_price=100.0,
            bid=99.99,
            ask=100.01,
            atr_bps=20.0,
            urgency=0.1,
            symbol="AAPL",
            quote_age_seconds=1.0,
            direction=float("nan"),
        )
        assert not b2.allowed, "NaN direction was silently accepted as long (+1.0)!"

    @given(
        g_hat=st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)
    )
    @settings(max_examples=50)
    def test_inv15_capital_router_tilt_never_overflows_and_redistribution_is_symmetric(
        self, g_hat: float
    ):
        """INV-15: tilt_factor never overflows; symmetric sibling sleeves get symmetric weights."""
        from src.capital_router import (
            SLEEVE_HL_CARRY,
            SLEEVE_HL_TSMOM,
            allocate_capital,
            tier_base_weights,
            tilt_factor,
        )

        tf = tilt_factor(g_hat)
        assert 0.5 <= tf <= 1.5

        w = tier_base_weights(20_000.0, alpaca_graduated=False)
        assert w[SLEEVE_HL_CARRY] == pytest.approx(w[SLEEVE_HL_TSMOM], rel=1e-9), (
            f"Asymmetric greedy redistribution: carry={w[SLEEVE_HL_CARRY]} vs tsmom={w[SLEEVE_HL_TSMOM]}"
        )

        alloc = allocate_capital(
            1e9,
            capacities={SLEEVE_HL_CARRY: 1000.0, SLEEVE_HL_TSMOM: 1000.0},
            alpaca_graduated=False,
        )
        assert abs(sum(alloc.weights.values()) - 1.0) <= 1e-9

    def test_inv16_rsi_never_nan_on_monotonic_uptrend(self):
        """INV-16: Strictly rising prices must have RSI == 100.0, never NaN."""
        from src.data import _rsi

        rising = pd.Series([100.0 + i for i in range(30)], dtype=float)
        rsi = _rsi(rising, window=14)
        tail = rsi.iloc[14:]
        assert not tail.isna().any(), "RSI returned NaN on strictly rising prices!"
        assert (tail == 100.0).all()

    def test_inv17_strategist_inf_prediction_fails_closed_no_nan_weights(self):
        """INV-17: +inf model predictions must fail closed, never become top positive edge."""
        from src.data import PointInTimeFeatureStore
        from src.strategist import InterdayStrategist, StrategistConfig

        cfg = StrategistConfig.from_config(core_universe=tuple(f"S{i}" for i in range(25)))
        strat = InterdayStrategist(config=cfg, feature_store=PointInTimeFeatureStore())
        raw = pd.Series(
            [0.001 + 0.0003 * i for i in range(24)] + [float("inf")],
            index=list(cfg.core_universe),
        )
        features = pd.DataFrame(index=list(cfg.core_universe))
        finalized = strat._finalize_expected_returns(raw, features)
        assert pd.isna(finalized["S24"]), (
            f"+inf prediction became finite positive edge {finalized['S24']}!"
        )

    def test_inv18_strategist_covariance_aligns_daily_across_equity_and_crypto(self):
        """INV-18: Cross-asset daily return panel must align on UTC date (not exact hour)."""
        from src.data import PointInTimeFeatureStore, PointInTimeRecord
        from src.strategist import InterdayStrategist, StrategistConfig

        store = PointInTimeFeatureStore()
        base = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
        prices = [100.0, 102.0, 101.0, 105.0, 104.0, 108.0, 110.0, 109.0, 113.0, 115.0]
        records = []
        for idx, px in enumerate(prices):
            day = base + timedelta(days=idx)
            t_eq = day.replace(hour=20)
            t_cr = day.replace(hour=23)
            records.append(
                PointInTimeRecord(
                    event_time=t_eq,
                    available_at=t_eq,
                    source="alpaca_daily",
                    entity_id="AAPL",
                    field="close",
                    value=px,
                )
            )
            records.append(
                PointInTimeRecord(
                    event_time=t_cr,
                    available_at=t_cr,
                    source="alpaca_daily",
                    entity_id="BTC/USD",
                    field="close",
                    value=px * 500.0,
                )
            )
        store.upsert_records(records)
        panel = store.return_panel(
            universe=["AAPL", "BTC/USD"], as_of=base + timedelta(days=15), lookback_days=20
        )
        cfg = StrategistConfig.from_config(core_universe=("AAPL", "BTC/USD"))
        strat = InterdayStrategist(config=cfg, feature_store=store)
        cov = strat.estimate_covariance(panel, halflife_days=63, shrinkage=0.2)
        corr = cov.loc["AAPL", "BTC/USD"] / math.sqrt(
            cov.loc["AAPL", "AAPL"] * cov.loc["BTC/USD", "BTC/USD"]
        )
        assert corr > 0.70, f"Identical equity/crypto series yielded broken correlation={corr:.4f}"

    def test_inv19_validation_g8_measures_model_portfolio_not_universe_mean_and_initial_dd(self):
        """INV-19: Panel validation mean_return must reflect model picks (AntiModel < 0), and initial DD < 0."""
        from src.validation import walk_forward_validate_panel

        dates = pd.date_range("2025-01-01", periods=120, freq="D", tz="UTC")
        rows = []
        for d in dates:
            rows.append(
                {
                    "timestamp": d,
                    "label_end": d + pd.Timedelta(days=1),
                    "symbol": "WIN",
                    "f1": 1.0,
                    "target": 0.05,
                }
            )
            rows.append(
                {
                    "timestamp": d,
                    "label_end": d + pd.Timedelta(days=1),
                    "symbol": "LOSE",
                    "f1": -1.0,
                    "target": -0.01,
                }
            )
        panel = pd.DataFrame(rows)

        class AntiModel:
            def fit(self, X_tr, y_tr):
                return self

            def predict(self, X_te):
                return -X_te["f1"].to_numpy(dtype=float)

        rep = walk_forward_validate_panel(
            panel=panel,
            feature_cols=["f1"],
            target_col="target",
            timestamp_col="timestamp",
            symbol_col="symbol",
            label_end_col="label_end",
            model_factory=AntiModel,
            n_splits=3,
            min_train_period=timedelta(days=30),
            test_period=timedelta(days=20),
            embargo=timedelta(days=1),
            transaction_cost_bps=0.0,
            top_quantile=0.5,
        )
        assert rep.aggregate["mean_return"] < 0.0, (
            f"AntiModel with -1% picks got positive mean_return={rep.aggregate['mean_return']}!"
        )
        assert rep.aggregate["worst_max_drawdown"] is not None and rep.aggregate["worst_max_drawdown"] < 0.0, (
            f"Losing model reported worst_max_drawdown={rep.aggregate['worst_max_drawdown']}!"
        )


# ===========================================================================
# INVARIANT GROUP 5: Multi-Venue Math (Polymarket, Kalshi, Hyperliquid, Gates)
# ===========================================================================


class TestVenueInvariants:
    """INV-20..INV-23: Kelly payoff math, Kalshi 1c quote, HL margin/liq/restart, graduation gate."""

    @given(
        payoff=st.floats(min_value=1.2, max_value=5.0, allow_nan=False, allow_infinity=False),
        p=st.floats(min_value=0.4, max_value=0.9, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=40)
    def test_inv20_polymarket_kelly_sign_matches_expected_edge(self, payoff: float, p: float):
        """INV-20: Positive expected edge (p * payoff > cost) must yield positive Kelly fraction."""
        from src.venues.polymarket_paper import authorize_trade

        cost = p + 0.3 * (p * payoff - p)
        if cost >= payoff - 0.05 or cost <= 0.01:
            return
        res = authorize_trade(
            p_lower=p,
            payoff=payoff,
            cost_per_contract=cost,
            intel_cost_usd=0.0,
            contracts=100.0,
            equity_usd=10_000.0,
        )
        assert res.kelly_full > 0.0, (
            f"Positive edge p*pay-cost={p*payoff - cost:.4f} got kelly_full={res.kelly_full}"
        )

    def test_inv21_kalshi_accepts_1_cent_quote(self):
        """INV-21: Legacy Kalshi 1-cent quote [1, 100] parses to 0.01."""
        from src.venues.kalshi_paper import parse_kalshi_orderbook

        now = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)
        snap = parse_kalshi_orderbook(
            {"orderbook": {"yes": [[1, 100], [50, 100]], "no": [[45, 100]]}},
            ticker="KX-TEST",
            received_at=now,
        )
        bid_prices = [lvl[0] for lvl in snap.bids]
        assert pytest.approx(0.01) in bid_prices

    def test_inv22_hl_carry_collateral_respects_dynamic_margin_and_no_wipe_on_restart(
        self, tmp_path: Path
    ):
        """INV-22: Topping up margin raises liquidation price; engine restart preserves realized PnL."""
        from src.venues.hl_offensive_engine import (
            HlOffensivePaperEngine,
            check_carry_collateral,
            plan_carry_entry,
        )

        plan = plan_carry_entry(
            coin="BTC",
            spot_pair="BTC/USDC",
            spot_price=100.0,
            perp_price=100.0,
            funding_ema_72h_apr=0.25,
            notional_usd=1000.0,
            sleeve_capital_usd=2000.0,
            leverage=2.0,
        )
        assert plan.authorized
        chk1 = check_carry_collateral(
            plan, mark_price=130.0, current_margin_usd=500.0, available_cash_usd=1000.0
        )
        assert chk1.top_up_usd > 0.0
        new_margin = chk1.new_margin_usd
        chk2 = check_carry_collateral(
            plan, mark_price=146.0, current_margin_usd=new_margin, available_cash_usd=1000.0
        )
        assert chk2.action != "close", (
            f"check_carry_collateral ignored current_margin_usd={new_margin} and closed at 146!"
        )

        db = tmp_path / "hl.db"
        eng1 = HlOffensivePaperEngine(state_path=db, hl_capital_usd=1000.0)
        eng1.store.upsert_sleeve_state(
            sleeve="2A",
            capital_usd=500.0,
            realized_pnl_usd=123.45,
            fees_usd=1.0,
            funding_usd=5.0,
            max_drawdown_pct=0.01,
            round_trips=3,
        )
        eng2 = HlOffensivePaperEngine(state_path=db, hl_capital_usd=1000.0)
        states = eng2.store.load_sleeve_states()
        assert states["2A"]["realized_pnl_usd"] == pytest.approx(123.45), (
            "HlOffensivePaperEngine.__init__ WIPED persisted sleeve PnL on restart!"
        )

    def test_inv23_graduation_gate_2b_requires_completed_replay(self):
        """INV-23: Engine 2B must NEVER graduate when replay_completed is False."""
        from ops.graduation_gate import evaluate_engine

        verdict = evaluate_engine(
            "2B",
            {
                "replay_completed": False,
                "replay_ci_low": 0.05,
                "live_paper_round_trips": 30,
                "net_expectancy": 10.0,
                "max_drawdown": 0.05,
            },
        )
        assert verdict.verdict != "GRADUATE_LIVE", (
            "Engine 2B graduated with replay_completed=False!"
        )


# ===========================================================================
# INVARIANT GROUP 6: LLM Budget Caps, System 1 Calibration/Triggers, Watchdog
# ===========================================================================


class TestLLMSystem1WatchdogInvariants:
    """INV-24..INV-36: AGY cap, S1 coverage/triggers/kill-switch, Watchdog, HL sim, Intel GPR."""

    def test_inv24_system1_live_calibration_gate_enforces_coverage_and_multi_day(self):
        """INV-24: Live calibration gate must reject 4% coverage and single-day degeneracy."""
        from src.system1.calibration import (
            CalibrationSample,
            evaluate_calibration,
            passes_calibration_gate,
        )

        t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
        samples_low_cov = [
            CalibrationSample(
                rubric_id="catalyst_authenticity",
                rubric_version="1",
                model_id="m1",
                decision_time=t0 + timedelta(days=i),
                decision="allow",
                p_best=0.95 if i < 2 else 0.05,
                outcome_correct=(i < 2),
            )
            for i in range(4)
        ] + [
            CalibrationSample(
                rubric_id="catalyst_authenticity",
                rubric_version="1",
                model_id="m1",
                decision_time=t0 + timedelta(days=i % 20),
                decision="abstain",
                p_best=0.5,
                outcome_correct=None,
            )
            for i in range(96)
        ]
        rep_low = evaluate_calibration(
            samples_low_cov,
            rubric_id="catalyst_authenticity",
            rubric_version="1",
            model_id="m1",
            out_of_sample=True,
            eval_window=(t0, t0 + timedelta(days=30)),
            kappa=1.0,
        )
        ok_low, _ = passes_calibration_gate(rep_low, mode="live")
        assert not ok_low, "Live calibration gate passed with only 4% coverage (4 decided samples)!"

        samples_one_day = [
            CalibrationSample(
                rubric_id="catalyst_authenticity",
                rubric_version="1",
                model_id="m1",
                decision_time=t0 + timedelta(minutes=i),
                decision="allow",
                p_best=0.85,
                outcome_correct=(i % 5 != 0),
            )
            for i in range(100)
        ]
        rep_1d = evaluate_calibration(
            samples_one_day,
            rubric_id="catalyst_authenticity",
            rubric_version="1",
            model_id="m1",
            out_of_sample=True,
            eval_window=(t0, t0 + timedelta(hours=2)),
            kappa=1.0,
        )
        ok_1d, _ = passes_calibration_gate(rep_1d, mode="live")
        assert not ok_1d, "Live calibration gate passed on 1 single UTC day of correlated samples!"

    def test_inv25_watchdog_detects_open_short_positions_and_stuck_activating(self, tmp_path: Path):
        """INV-25: Watchdog must recognize short lots (qty < 0) as open positions, and activating != healthy."""
        from ops.watchdog import _ACTIVE_STATES, detect_positions_open

        inv_path = tmp_path / "inventory_state.json"
        inv_path.write_text(json.dumps({"AAPL": [[-10.0, 200.0]]}), encoding="utf-8")
        opened, _src = detect_positions_open([inv_path])
        assert opened is True, (
            "Watchdog misclassified open short position (-10 AAPL) as FLAT!"
        )
        assert "activating" not in _ACTIVE_STATES, (
            "Watchdog classifies stuck 'activating' service as healthy 'active'!"
        )

    def test_inv26_llm_agy_call_cap_never_escalates_to_paid_openrouter(self, tmp_path: Path):
        """INV-26: Exhausting free AGY daily_call_cap must NOT silently escalate to paid OpenRouter."""
        from src.llm.ledger import BudgetLedger
        from src.llm.models import ChatResponse, ModelSpec, RoleRoute, Usage
        from src.llm.service import LLMService

        class FakeClient:
            def __init__(self, provider: str):
                self.provider = provider
                self.calls = 0

            def chat(self, req, **kw):
                self.calls += 1
                return ChatResponse(
                    model_id=req.model_id,
                    requested_model_id=req.model_id,
                    provider=self.provider,
                    content='{"ok": true}',
                    usage=Usage(
                        prompt_tokens=10,
                        completion_tokens=10,
                        provider_cost_usd=Decimal("0.01"),
                    ),
                    latency_ms=10,
                    raw={},
                )

        agy = FakeClient("antigravity")
        openrouter = FakeClient("openrouter")
        ledger = BudgetLedger(tmp_path / "llm.db", daily_limit_usd=Decimal("2.00"))
        t_ver = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
        agy_spec = ModelSpec(
            model_id="antigravity/test-free",
            provider="antigravity",
            tier="B",
            price_in_per_m=Decimal("0"),
            price_out_per_m=Decimal("0"),
            price_cache_read_per_m=Decimal("0"),
            price_cache_write_per_m=Decimal("0"),
            context_window=128_000,
            supports_structured_outputs=True,
            supports_logprobs=False,
            supports_reasoning_effort=False,
            verified_at=t_ver,
            source="test",
        )
        or_spec = ModelSpec(
            model_id="google/gemini-4-carbon",
            provider="openrouter",
            tier="B",
            price_in_per_m=Decimal("2.00"),
            price_out_per_m=Decimal("10.00"),
            price_cache_read_per_m=Decimal("0"),
            price_cache_write_per_m=Decimal("0"),
            context_window=128_000,
            supports_structured_outputs=True,
            supports_logprobs=False,
            supports_reasoning_effort=False,
            verified_at=t_ver,
            source="test",
        )
        route = RoleRoute(
            role="curator",
            tier="B",
            primary=agy_spec,
            fallbacks=(or_spec,),
            max_output_tokens=100,
            temperature=0.0,
            daily_call_cap=2,
        )
        from src.llm.router import ResolvedRoute

        class FakeRouter:
            def __init__(self, r):
                self._r = r

            def resolve_route(self, role, **kw):
                return ResolvedRoute(
                    route=self._r, reason="test", is_fresh=True, freshness_warnings=()
                )

        svc = LLMService(
            router=FakeRouter(route),
            ledger=ledger,
            agy_client=agy,
            openrouter_client=openrouter,
        )
        from src.llm.models import RenderedPrompt

        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
        def _rp(tag: str) -> RenderedPrompt:
            return RenderedPrompt(
                role="curator",
                template_id="curator",
                template_version="1",
                schema_id="curator",
                schema_version="1",
                messages=({"role": "user", "content": tag},),
                json_schema=schema,
                response_format={"type": "json_schema", "json_schema": {"name": "curator", "schema": schema}},
                cache_control=(),
                prefix_hash=hashlib.sha256(b"p").hexdigest(),
                prompt_hash=hashlib.sha256(tag.encode()).hexdigest(),
            )
        r1 = svc.call("curator", _rp("p1"))
        r2 = svc.call("curator", _rp("p2"))
        r3 = svc.call("curator", _rp("p3"))
        assert r1.ok and r2.ok
        assert openrouter.calls == 0, (
            f"Hitting AGY daily_call_cap=2 silently escalated to PAID OpenRouter ({openrouter.calls} calls)!"
        )
        assert not r3.ok

    @given(
        weights_raw=st.lists(
            st.floats(min_value=-2.0, max_value=2.0, allow_nan=False, allow_infinity=False),
            min_size=2,
            max_size=12,
        ),
        gross_cap=st.floats(min_value=0.2, max_value=1.5, allow_nan=False, allow_infinity=False),
        net_cap=st.floats(min_value=0.1, max_value=1.0, allow_nan=False, allow_infinity=False),
        sym_cap=st.floats(min_value=0.05, max_value=0.5, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=80)
    def test_inv27_signed_exposure_caps_preserve_gross_net_and_symbol_bounds(
        self, weights_raw, gross_cap, net_cap, sym_cap
    ):
        """INV-27: _apply_exposure_caps must simultaneously satisfy gross, net, and per-symbol caps."""
        from src.data import PointInTimeFeatureStore
        from src.strategist import InterdayStrategist, StrategistConfig

        syms = [f"S{i}" for i in range(len(weights_raw))]
        cfg = StrategistConfig.from_config(core_universe=tuple(syms))
        cfg = type(cfg)(
            **{
                **cfg.__dict__,
                "max_gross_exposure": gross_cap,
                "max_net_exposure": net_cap,
                "max_symbol_weight": sym_cap,
                "allow_core_shorts": True,
            }
        )
        strat = InterdayStrategist(config=cfg, feature_store=PointInTimeFeatureStore())
        w = pd.Series(weights_raw, index=syms, dtype=float)
        capped = strat._apply_exposure_caps(w, gross_cap=gross_cap)
        assert float(capped.abs().sum()) <= gross_cap + 1e-6, (
            f"Gross {float(capped.abs().sum()):.6f} > gross_cap {gross_cap:.6f}"
        )
        assert abs(float(capped.sum())) <= net_cap + 1e-6, (
            f"|Net| {abs(float(capped.sum())):.6f} > net_cap {net_cap:.6f}"
        )
        assert float(capped.abs().max()) <= sym_cap + 1e-6, (
            f"Max |w| {float(capped.abs().max()):.6f} > sym_cap {sym_cap:.6f}"
        )

    def test_inv28_regime_classifier_ignores_missing_feature_rows(self):
        """INV-28: Zero-filled *_missing rows must not dilute a crisis into growth_slowdown."""
        from src.data import PointInTimeFeatureStore
        from src.strategist import InterdayStrategist, StrategistConfig

        syms = [f"S{i}" for i in range(10)]
        cfg = StrategistConfig.from_config(core_universe=tuple(syms))
        strat = InterdayStrategist(config=cfg, feature_store=PointInTimeFeatureStore())
        rows = []
        for _ in range(5):
            rows.append(
                {
                    "drawdown_252": -0.30,
                    "drawdown_252_missing": 0.0,
                    "vol_63": 0.50,
                    "vol_63_missing": 0.0,
                    "cpi_yoy": 0.02,
                    "cpi_yoy_missing": 0.0,
                    "curve_10y_2y": 0.01,
                    "curve_10y_2y_missing": 0.0,
                }
            )
        for _ in range(5):
            rows.append(
                {
                    "drawdown_252": 0.0,
                    "drawdown_252_missing": 1.0,
                    "vol_63": 0.0,
                    "vol_63_missing": 1.0,
                    "cpi_yoy": 0.0,
                    "cpi_yoy_missing": 1.0,
                    "curve_10y_2y": 0.0,
                    "curve_10y_2y_missing": 1.0,
                }
            )
        feats = pd.DataFrame(rows, index=syms)
        regime = strat._classify_regime(feats)
        assert regime == "crisis", f"Missing rows diluted crisis into {regime!r}!"

    def test_inv29_turnover_dampening_applies_to_short_increases(self):
        """INV-29: Turnover dampening & cooldown must apply symmetrically to short exposure increases."""
        from src.tactical_executor import apply_turnover_dampening

        t0 = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)
        damped, cooldown_hit = apply_turnover_dampening(
            -0.08,
            last_increase_at=t0,
            now=t0 + timedelta(seconds=10),
            enabled=True,
        )
        assert cooldown_hit or abs(damped) < 0.08, (
            f"Short increase delta=-0.08 completely bypassed dampening/cooldown: ({damped}, {cooldown_hit})"
        )

    def test_inv30_system1_trigger_includes_source_url_and_no_cross_symbol_drop(self):
        """INV-30: Trigger detail must carry source_url and evaluating symbol A must not drop symbol B."""
        from src.system1.triggers import TriggerController

        t1 = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)
        ev_a = {
            "event_id": "ev-aapl-1",
            "source": "sec_8k",
            "symbol": "AAPL",
            "entity_ids": ("equity:US:AAPL",),
            "title": "AAPL 8-K Item 2.02",
            "url": "https://www.sec.gov/Archives/edgar/data/320193/aapl.htm",
            "event_time": t1 - timedelta(seconds=10),
            "available_at": t1 - timedelta(seconds=10),
            "gate_passed": True,
            "tier": 1,
            "contradicts_thesis": True,
        }
        ev_b = {
            "event_id": "ev-msft-1",
            "source": "sec_8k",
            "symbol": "MSFT",
            "entity_ids": ("equity:US:MSFT",),
            "title": "MSFT 8-K Item 2.02",
            "url": "https://www.sec.gov/Archives/edgar/data/789019/msft.htm",
            "event_time": t1 - timedelta(seconds=10),
            "available_at": t1 - timedelta(seconds=10),
            "gate_passed": True,
            "tier": 1,
            "contradicts_thesis": True,
        }
        ctrl = TriggerController(events_loader=lambda as_of: [ev_a, ev_b])
        res_a = ctrl.collect_triggers(symbol="AAPL", now=t1)
        trigs_a = getattr(res_a, "triggers", res_a)
        assert any(t.detail.get("source_url") for t in trigs_a), (
            f"Trigger detail missing source_url: {trigs_a}"
        )
        res_b = ctrl.collect_triggers(symbol="MSFT", now=t1)
        trigs_b = getattr(res_b, "triggers", res_b)
        assert len(trigs_b) >= 1, "Evaluating AAPL at T1 dropped MSFT's trigger at T1!"

    def test_inv31_system1_kill_switch_fails_closed_on_ledger_error(self, tmp_path: Path):
        """INV-31: Kill switch must fail closed on ledger errors (never propagate unhandled error)."""
        from src.system1.kill_switch import SystemOneKillSwitch
        from src.system1.ledger import SystemOneLedgerError

        class ExplodingLedger:
            def is_halted(self, now=None):
                raise SystemOneLedgerError("corrupt db")

        ks = SystemOneKillSwitch(
            kill_file_path=tmp_path / "kill",
            ledger=ExplodingLedger(),
            enabled=True,
        )
        assert ks.is_engaged() is True, "Kill switch raised instead of failing closed!"

    def test_inv32_hl_spot_perp_carry_exact_liq_and_no_post_exit_dd_or_gap_windfall(self):
        """INV-32: Exact short liq price; gap liquidation never fabricates windfall; post-exit ticks never inflate DD."""
        from src.venues.hl_offensive_engine import plan_carry_entry, simulate_spot_perp_carry

        plan = plan_carry_entry(
            coin="BTC",
            spot_pair="BTC/USDC",
            spot_price=100.0,
            perp_price=100.0,
            funding_ema_72h_apr=0.25,
            notional_usd=1000.0,
            sleeve_capital_usd=2000.0,
            leverage=2.0,
        )
        assert plan.authorized
        assert plan.liquidation_price <= 143.0, (
            f"Optimistic short liq price {plan.liquidation_price} (expected <= 142.86)"
        )

        ticks = [
            {"spot_price": 100.0, "mark_price": 100.0, "funding_hourly": -0.0001}
            for _ in range(6)
        ] + [
            {"spot_price": 100.0, "mark_price": 140.0, "funding_hourly": 0.0}
            for _ in range(6)
        ]
        sim = simulate_spot_perp_carry(plan, hourly_ticks=ticks, equity_usd=1500.0)
        assert sim.max_drawdown_pct < 0.05, (
            f"Post-exit ticks inflated max_drawdown_pct to {sim.max_drawdown_pct:.4f}!"
        )

        gap_ticks = [{"spot_price": 200.0, "mark_price": 200.0, "funding_hourly": 0.0}]
        gap_sim = simulate_spot_perp_carry(plan, hourly_ticks=gap_ticks, equity_usd=1500.0)
        assert gap_sim.liquidated is True
        assert gap_sim.net_pnl_usd <= 50.0, (
            f"Gap liquidation fabricated windfall profit net_pnl_usd={gap_sim.net_pnl_usd:.2f}!"
        )

    def test_inv33_llm_schema_validator_rejects_overflow_to_inf(self):
        """INV-33: JSON number 1e400 must NEVER pass validation as float('inf')."""
        from src.llm.prompts import SchemaValidationError, validate_json_output

        schema = {
            "type": "object",
            "properties": {"x": {"type": "number"}},
            "required": ["x"],
        }
        with pytest.raises(SchemaValidationError):
            val = validate_json_output('{"x": 1e400}', schema)
            assert math.isfinite(val["x"])

    def test_inv34_tournament_does_not_double_count_system1_budget(self, tmp_path: Path):
        """INV-34: Tournament scorecard must not double-count budget_days + reservations."""
        from ops.offensive_tournament import collect_ledger

        db = tmp_path / "system1_budget_ledger.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE budget_days (day TEXT PRIMARY KEY, spent_usd TEXT)")
        conn.execute("CREATE TABLE reservations (id TEXT PRIMARY KEY, cost_usd TEXT)")
        conn.execute("INSERT INTO budget_days VALUES ('2026-06-01', '0.05')")
        conn.execute("INSERT INTO reservations VALUES ('r1', '0.05')")
        conn.commit()
        conn.close()

        snap = collect_ledger("system1", db)
        c_intel = snap.extra.get("c_intel_usd", 0.0)
        assert c_intel == pytest.approx(0.05, rel=1e-6), (
            f"Double-counted system1 c_intel_usd: got {c_intel} instead of 0.05"
        )

    def test_inv35_intel_gpr_shock_z_computable_from_260_daily_observations(self, tmp_path: Path):
        """INV-35: 260 daily GPR events must produce a finite intel:gpr_shock_z."""
        from src.intel.service import IntelService
        from src.intel.store import IntelStore

        store = IntelStore(tmp_path / "intel.db")
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        events = []
        for i in range(260):
            ts = t0 + timedelta(days=i)
            val = 100.0 + (i % 5) * 2.0 + (50.0 if i == 259 else 0.0)
            events.append(
                _make_intel_event(
                    event_id=f"gpr-{i}",
                    source="gpr",
                    entity_ids=(),
                    title=f"Geopolitical risk GPRD daily index {i}",
                    url="https://www.matteoiacoviello.com/gpr.htm",
                    ts=ts,
                    raw={"gpr": val, "value": val},
                )
            )
        store.append(events)
        svc = IntelService(intel_store=store)
        mat = svc.derive_intel_features(symbols=["MACRO"], as_of=t0 + timedelta(days=259, hours=1))
        gpr_recs = [r for r in mat.records if r.field == "intel:gpr_shock_z"]
        assert gpr_recs and gpr_recs[0].value is not None and math.isfinite(gpr_recs[0].value), (
            f"intel:gpr_shock_z was unreachable across 260 daily observations: {gpr_recs}"
        )

    def test_inv36_venues_runner_error_keys_match_sections(self):
        """INV-36: _venue_error must update state['pm']['errors'] and state['hl']['errors']."""
        from ops.venues_paper_runner import _fresh_state, _venue_error

        s = _fresh_state()
        _venue_error(s, "polymarket", RuntimeError("HTTP 404"))
        _venue_error(s, "hyperliquid", RuntimeError("timeout"))
        assert s["pm"]["errors"] == 1, f"state['pm']['errors'] stayed {s['pm']['errors']}!"
        assert s["hl"]["errors"] == 1, f"state['hl']['errors'] stayed {s['hl']['errors']}!"
