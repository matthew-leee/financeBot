"""SPEC-W2-01 / FBOT-03(a): sentiment is a VETO, the Active Pivot is retired.

The legacy ``process_symbol`` path must place NO order when the daily sentiment
score is explicitly weak. Inverse ETFs are reachable only through the explicit
macro-breakdown overlay (``MACRO_HEDGE_OVERLAY_ENABLED`` + confirmed RISK_OFF +
correlation bound + all-in net-edge hurdle), which is disabled by default.
"""

from __future__ import annotations

import ast
import importlib
import json
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src import execution
from src.trade_log import ORDER_ACK_LOG_COLUMNS
# Reuse the hardened harness (broker/model/pass doubles) instead of forking a
# second set: sells and early refusals are exercised on BOTH loop paths.
from tests.test_execution_hardening import (
    Broker as _HardenedBroker,
    Model as _HardenedModel,
    _bars as _hardened_bars,
    _ctx as _hardened_ctx,
    _pos as _hardened_pos,
    _snap as _hardened_snap,
)


class FakeModel:
    """Deterministic model double carrying the SPEC-W2-04 entry evidence."""

    def __init__(
        self,
        prob_up: float,
        expected_return: float = 0.02,  # 200 bps over one day
        horizon_days: int = 1,
    ) -> None:
        self.prob_up = prob_up
        self.expected_return = expected_return
        self.horizon_days = horizon_days

    def predict_up_proba(self, features_row: pd.DataFrame) -> float:
        assert len(features_row) == 1
        return self.prob_up


class FakeBroker:
    def __init__(self, held_qty: float = 0.0, *, quote: dict | None = None) -> None:
        self.held_qty = held_qty
        self.orders: list[tuple[str, float, str]] = []
        self.intents: list = []
        self._quote = quote

    def get_position_qty(self, symbol: str) -> float:
        return self.held_qty

    def get_open_positions(self) -> list:
        return []

    def get_quote(self, symbol: str):
        """Fresh symbol book; ``None`` models a broker with no usable quote."""
        if self._quote is not None:
            return self._quote
        return {"bid": 99.99, "ask": 100.01, "timestamp": datetime.now(timezone.utc)}

    def submit_order_intent(self, intent, client_order_id: str):
        """SPEC-W2-04 I2: an entry must be a LIMIT order with a real price."""
        assert intent.order_style == "limit"
        assert intent.limit_price is not None and intent.limit_price > 0
        self.intents.append(intent)
        self.orders.append((intent.symbol, intent.quantity, intent.side))
        return "fake-order-id"

    def submit_market_order(self, symbol: str, qty: float, side: str) -> bool:
        self.orders.append((symbol, qty, side))
        return True


def _bars_from_returns(returns: np.ndarray) -> pd.DataFrame:
    """Build daily OHLCV bars whose close pct_change reproduces `returns`."""
    n = len(returns)
    index = pd.date_range(
        datetime(2026, 1, 1, tzinfo=timezone.utc), periods=n, freq="D"
    )
    close = pd.Series(100.0 * np.cumprod(1.0 + returns), index=index, dtype="float64")
    return pd.DataFrame(
        {
            "open": close.shift(1).fillna(close.iloc[0]),
            "high": close * 1.02,
            "low": close * 0.98,
            "close": close,
            "volume": [1000 + (i % 9) * 30 for i in range(n)],
        },
        index=index,
    )


def _correlation_universe(n: int = 40) -> dict[str, pd.DataFrame]:
    """
    Deterministic price universe where PSQ is the strongest negative hedge.

      AAPL : base returns
      PSQ  : exact inverse of AAPL  -> corr = -1.0 (selected)
      SH   : partial inverse + noise -> corr in (-1, 0)
      BITI : same as AAPL           -> corr = +1.0
      SARK : flat (zero variance)   -> corr NaN -> skipped
    """
    rng = np.random.default_rng(0)
    r_aapl = rng.normal(0.0, 0.01, n)
    return {
        "AAPL": _bars_from_returns(r_aapl),
        "PSQ": _bars_from_returns(-r_aapl),
        "SH": _bars_from_returns(-0.3 * r_aapl + rng.normal(0.0, 0.01, n)),
        "BITI": _bars_from_returns(r_aapl.copy()),
        "SARK": _bars_from_returns(np.zeros(n)),
    }


def _install_mock_fetch(monkeypatch, universe: dict[str, pd.DataFrame]) -> None:
    def _fetch(symbol, lookback_days):  # noqa: ANN001 - mirrors fetch_bars signature
        return universe.get(symbol, pd.DataFrame())

    monkeypatch.setattr(execution, "fetch_bars", _fetch)


def _isolate_paths(monkeypatch, tmp_path):
    ack_path = tmp_path / "order_acks_log.csv"
    trades_path = tmp_path / "trades_log.csv"
    monkeypatch.setattr(config, "ORDER_ACK_LOG_PATH", str(ack_path))
    monkeypatch.setattr(config, "TRADES_LOG_PATH", str(trades_path))
    monkeypatch.setattr(config, "INVENTORY_STATE_PATH", str(tmp_path / "inventory.json"))
    return ack_path, trades_path


def _fresh_macro_quote(**overrides) -> dict:
    """Fresh, timestamped bid/ask evidence for the overlay's net-edge hurdle.

    A 2 bps quoted spread at $100 with the default equity cost model is
    2 + 2*2 (slippage floor) + 5 (safety) = 11 bps all-in -- the REAL cost basis
    the overlay must clear (never the retired static 20 bps estimate).
    """
    evidence = {
        "bid": 99.99,
        "ask": 100.01,
        "quote_age_seconds": 0.0,
        "atr_bps": 0.0,
        "horizon_days": 1,
    }
    evidence.update(overrides)
    return evidence


def _risk_off_state(*, expected_edge_bps: float = 50.0, **overrides) -> dict:
    """A fresh, confirmed macro-breakdown state with a passing real net edge.

    50 bps expected vs the measured 11 bps all-in cost for the 2 bps quote =>
    net +39 bps. ``as_of`` is generated at call time: the overlay refuses a
    macro state that is not provably fresh.
    """
    state = {
        "state": "RISK_OFF_CONFIRMED",
        "risk_off_confirmed": True,
        "as_of": datetime.now(timezone.utc),
        "stale": False,
        "expected_edge_bps": expected_edge_bps,
    }
    state.update(_fresh_macro_quote())
    state.update(overrides)
    return state


# ---------------------------------------------------------------------------
# I1/I2 -- the veto and the preserved neutral pass
# ---------------------------------------------------------------------------


def test_explicit_weak_sentiment_places_no_order(monkeypatch, tmp_path, capsys) -> None:
    """I1: score 4.0 => zero broker orders, no ACK row, no trade row."""
    ack_path, trades_path = _isolate_paths(monkeypatch, tmp_path)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)  # strong BUY

    execution.process_symbol("AAPL", model, broker, {"AAPL": {"score": 4.0}})

    assert broker.orders == []
    assert not ack_path.exists() or ack_path.read_text(encoding="utf-8").strip() == ""
    assert not trades_path.exists()
    # I5: machine-readable decline reason, not just silence.
    assert "declined_weak_sentiment" in capsys.readouterr().out


def test_explicit_weak_sentiment_never_buys_inverse_etf(monkeypatch, tmp_path) -> None:
    """The retired pivot must never be reachable from the default path."""
    _isolate_paths(monkeypatch, tmp_path)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    execution.process_symbol("AAPL", model, broker, {"AAPL": {"score": 3.0}})

    assert broker.orders == []
    ordered = {sym for sym, _, _ in broker.orders}
    assert ordered & {"PSQ", "SH", "DOG"} == set()
    assert ordered & set(config.INVERSE_SAFE_LIST) == set()


def test_missing_sentiment_still_neutral_pass(monkeypatch, tmp_path) -> None:
    """I2: an empty report keeps the WIP neutral-pass behavior (no regression)."""
    monkeypatch.setattr(config, "TRADES_LOG_PATH", str(tmp_path / "trades_log.csv"))
    monkeypatch.setattr(config, "INVENTORY_STATE_PATH", str(tmp_path / "inventory.json"))
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    # Empty report -> no score -> NEUTRAL-PASS -> buy the target directly.
    execution.process_symbol("AAPL", model, broker, {})

    assert len(broker.orders) == 1
    assert broker.orders[0][0] == "AAPL"


def test_strong_sentiment_buys_target_directly(monkeypatch, tmp_path) -> None:
    ack_path, trades_path = _isolate_paths(monkeypatch, tmp_path)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)
    strong_sentiment = {"AAPL": {"score": 7.0}}  # clears the gate -> direct buy

    execution.process_symbol("AAPL", model, broker, strong_sentiment)

    assert len(broker.orders) == 1
    assert broker.orders[0][0] == "AAPL"
    assert broker.orders[0][2] == "buy"

    # Submission truth only: ACK schema, no PnL, and no fabricated fill row.
    assert ack_path.exists()
    logged = pd.read_csv(ack_path)
    assert list(logged.columns) == ORDER_ACK_LOG_COLUMNS
    assert "pnl" not in logged.columns
    assert len(logged) == 1
    row = logged.iloc[0]
    assert row["ticker"] == "AAPL"
    assert row["side"] == "buy"
    assert row["status"] == "accepted"

    assert not trades_path.exists()


# ---------------------------------------------------------------------------
# I3 -- the macro overlay is the only inverse-ETF route, and it is opt-in
# ---------------------------------------------------------------------------


def test_macro_overlay_requires_explicit_flag(monkeypatch, tmp_path) -> None:
    """Flag OFF => even a confirmed RISK_OFF state buys nothing."""
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    _isolate_paths(monkeypatch, tmp_path)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}},
        macro_state=_risk_off_state(),
    )

    assert broker.orders == []


@pytest.mark.parametrize(
    "macro_state",
    [
        {"state": "NEUTRAL", "risk_off_confirmed": False, "expected_edge_bps": 80.0},
        # A stress rate regime ALONE is information, not a hedge mandate.
        {"state": "CREDIT_STRESS", "risk_off_confirmed": False, "expected_edge_bps": 80.0},
        # Risk-off confirmed but the edge does not clear the all-in cost.
        {
            "state": "RISK_OFF_CONFIRMED",
            "risk_off_confirmed": True,
            "expected_edge_bps": 5.0,
        },
        # No macro state at all: fail closed.
        None,
    ],
)
def test_macro_overlay_requires_risk_off_and_edge(
    monkeypatch, tmp_path, macro_state
) -> None:
    """Flag ON but an unconfirmed/missing breakdown or a failed edge => no hedge."""
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _isolate_paths(monkeypatch, tmp_path)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}}, macro_state=macro_state
    )

    assert broker.orders == []


def test_macro_overlay_allowed_on_confirmed_breakdown_with_edge(
    monkeypatch, tmp_path
) -> None:
    """Flag ON + RISK_OFF_CONFIRMED + passing net edge => the hedge IS allowed."""
    ack_path, _ = _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}},
        macro_state=_risk_off_state(),
    )

    assert len(broker.orders) == 1
    assert broker.orders[0][0] == "PSQ"  # strongest negative correlation
    assert broker.orders[0][2] == "buy"

    logged = pd.read_csv(ack_path)
    assert list(logged.columns) == ORDER_ACK_LOG_COLUMNS
    assert logged.iloc[0]["ticker"] == "PSQ"


def test_macro_overlay_rejects_a_bare_net_edge_claim(monkeypatch, tmp_path) -> None:
    """Lead F1: ``net_edge_bps`` alone is NOT an expected return.

    The retired fallback reconstructed ``expected`` as ``net + modelled_cost`` --
    assuming the very cost the hurdle exists to measure. With no explicit
    ``expected_edge_bps``/``expected_return`` the overlay must fail closed with
    ``net_edge_missing`` and place no order, even though the quote is fresh.
    """
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    state = _risk_off_state(net_edge_bps=25.0)
    state.pop("expected_edge_bps")

    decision = execution.macro_overlay_preconditions(macro_state=state)
    assert decision.allowed is False
    assert decision.reason == "net_edge_missing"

    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}}, macro_state=state
    )
    assert broker.orders == []


@pytest.mark.parametrize(
    "evidence",
    [
        {"expected_edge_bps": 500.0},
        {"expected_return": 0.05},  # 500 bps as a fraction
        {"net_edge_bps": 500.0},  # a net claim is meaningless without a cost
    ],
)
def test_macro_overlay_rejects_a_bare_edge_claim_without_a_quote(
    monkeypatch, tmp_path, evidence
) -> None:
    """A bps/return/net claim with no fresh quote has no cost evidence."""
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)
    state = {
        "state": "RISK_OFF_CONFIRMED",
        "risk_off_confirmed": True,
        "as_of": datetime.now(timezone.utc),
        "stale": False,
        "horizon_days": 1,
        **evidence,
    }

    decision = execution.macro_overlay_preconditions(macro_state=state)
    assert decision.allowed is False
    assert decision.reason in {"missing_quote", "net_edge_missing"}

    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}}, macro_state=state
    )
    assert broker.orders == []


@pytest.mark.parametrize(
    "stale_overrides",
    [
        # A 2020 decision stamp can never justify a 2026 hedge.
        {"as_of": datetime(2020, 3, 16, 15, 0, tzinfo=timezone.utc)},
        # The rate guard's own stale flag is authoritative.
        {"stale": True},
        # No timestamp at all: freshness is unknown, so it fails closed.
        {"as_of": None},
    ],
)
def test_macro_overlay_rejects_a_stale_macro_state(
    monkeypatch, tmp_path, stale_overrides
) -> None:
    """SPEC-W2-01: an unfresh macro breakdown never authorizes a hedge."""
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)
    state = _risk_off_state(**stale_overrides)

    decision = execution.macro_overlay_preconditions(macro_state=state)
    assert decision.allowed is False
    assert decision.reason in {"macro_state_stale", "macro_state_missing_as_of"}

    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}}, macro_state=state
    )
    assert broker.orders == []


def test_macro_overlay_rejects_21bps_edge_that_only_cleared_the_static_estimate(
    monkeypatch, tmp_path
) -> None:
    """21 bps > the retired 20 bps static estimate, but < the real all-in cost.

    A 20 bps quoted spread makes the real round trip 20 + 4 (slippage floor) +
    5 (safety) = 29 bps, so a 21 bps claim nets -8 bps. The old static fallback
    allowed it at ``cost=20.0``; the shared SPEC-W2-04 hurdle must refuse it.
    """
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    # 20 bps quoted spread around a $100 mid (still under MAX_SPREAD_BPS=25).
    wide_quote = _fresh_macro_quote(bid=99.90, ask=100.10)
    state = _risk_off_state(expected_edge_bps=21.0, **wide_quote)
    assert 21.0 > config.ESTIMATED_ROUND_TRIP_COST_BPS  # the old static hurdle

    decision = execution.macro_overlay_preconditions(macro_state=state)
    assert decision.allowed is False
    assert decision.reason == "net_edge_failed"
    assert decision.expected_edge_bps == pytest.approx(21.0)
    assert decision.all_in_cost_bps == pytest.approx(29.0)
    assert decision.net_edge_bps == pytest.approx(-8.0)

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)
    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}}, macro_state=state
    )
    assert broker.orders == []


def test_macro_overlay_accepts_stress_regime_with_confirmation(
    monkeypatch, tmp_path
) -> None:
    """A stress rate regime + explicit risk-off confirmation also authorizes it."""
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    execution.process_symbol(
        "AAPL",
        model,
        broker,
        {"AAPL": {"score": 4.0}},
        macro_state={
            **_risk_off_state(expected_edge_bps=60.0),
            "state": "CREDIT_STRESS",
        },
    )

    assert [order[0] for order in broker.orders] == ["PSQ"]


def test_legacy_pivot_alias_is_overlay_guarded(monkeypatch, tmp_path) -> None:
    """``_pivot_to_hedge`` stays importable but can never bypass the overlay."""
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    _isolate_paths(monkeypatch, tmp_path)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    decision = execution._pivot_to_hedge("AAPL", broker)

    assert decision.allowed is False
    assert decision.reason == "overlay_disabled"
    assert broker.orders == []


# ---------------------------------------------------------------------------
# Lead F1: EVERY exposure-increasing buy runs the ONE net-edge hurdle and is
# submitted as a LIMIT order at ``breakdown.limit_price_buy`` (I1/I2/I5)
# ---------------------------------------------------------------------------


def _pass_ctx(*, sentiment: dict | None = None, active=("AAPL",), equity: float = 1000.0):
    """A trusted, flat pass context with a risk policy that permits a small buy."""
    from src.broker import BrokerRiskSnapshot
    from src.guardrails import RiskPolicy

    snapshot = BrokerRiskSnapshot(
        equity=equity,
        positions=[],
        open_orders=[],
        equity_ok=True,
        positions_ok=True,
        open_orders_ok=True,
    )
    policy = RiskPolicy(
        profile="test",
        max_position_pct=None,
        max_gross_exposure_pct=None,
        daily_loss_pct=None,
        max_position_size_abs=5.0,
        daily_loss_limit_abs=10.0,
        max_open_positions=3,
    )
    return execution._Pass(
        policy=policy,
        snapshot=snapshot,
        market_open=True,
        sentiment=sentiment or {},
        active_target_keys={execution._norm_key(symbol) for symbol in active},
    )


def _edge_log(captured: str, symbol: str) -> dict:
    """The parsed ``[edge] <symbol>: {...}`` EdgeBreakdown logged for ``symbol``."""
    prefix = f"[edge] {symbol}: "
    payloads = [
        line[len(prefix):]
        for line in captured.splitlines()
        if line.startswith(prefix)
    ]
    assert payloads, f"no [edge] EdgeBreakdown was logged for {symbol}"
    # SPEC-W2-04 I5: the payload is machine-readable, so a later analyst can
    # recompute the hurdle exactly.
    return json.loads(payloads[-1])


def _stale_quote() -> dict:
    return {
        "bid": 99.99,
        "ask": 100.01,
        "timestamp": datetime.now(timezone.utc) - timedelta(hours=2),
    }


@pytest.mark.parametrize("fractionable", [True, False])
def test_hardened_buy_runs_the_hurdle_and_submits_a_limit_order(
    monkeypatch, tmp_path, capsys, fractionable
) -> None:
    """Fractionable AND non-fractionable sizing share the same entry contract."""
    _isolate_paths(monkeypatch, tmp_path)
    price = 100.0 if fractionable else 2.5
    quote = {
        "bid": price * 0.9999,
        "ask": price * 1.0001,
        "timestamp": datetime.now(timezone.utc),
    }
    broker = FakeBroker(held_qty=0.0, quote=quote)
    broker.is_fractionable = lambda symbol: fractionable
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    execution._hardened_buy(
        broker, "AAPL", price, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is True
    # I2: the entry is a LIMIT order priced by the breakdown, never a market buy.
    assert len(broker.intents) == 1
    intent = broker.intents[0]
    assert intent.order_style == "limit"
    assert 0.0 < intent.limit_price <= quote["ask"]
    assert breakdown["limit_price_buy"] == pytest.approx(intent.limit_price)
    assert [order[0] for order in broker.orders] == ["AAPL"]
    assert broker.orders[0][2] == "buy"
    assert ctx.telemetry.submitted == 1
    if fractionable:
        assert broker.orders[0][1] == pytest.approx(
            execution.clamp_position_size(config.MAX_POSITION_SIZE, price)
        )
    else:
        assert broker.orders[0][1] == 2.0  # floor($5 cap / $2.50) whole shares


def test_resize_buy_topup_runs_the_hurdle_and_submits_a_limit_order(
    monkeypatch, tmp_path, capsys
) -> None:
    """The Gardener top-up is an exposure increase: same hurdle, same LIMIT."""
    _isolate_paths(monkeypatch, tmp_path)
    # A STATED zero age: the book is fresh evidence regardless of clock reads
    # (a future-dated stamp is now refused, SPEC-W2-04 I3 / 0A-4a).
    broker = FakeBroker(
        held_qty=1.0,
        quote={"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0.0},
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    added = execution._resize_buy(
        broker,
        "AAPL",
        100.0,
        ctx,
        5.0,
        mode="topup",
        is_fractionable=True,
        state={},
        now=datetime.now(timezone.utc),
        model=FakeModel(0.99),
    )

    assert added is True
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is True
    assert len(broker.intents) == 1
    assert broker.intents[0].order_style == "limit"
    assert broker.intents[0].reason == "gardener_topup"
    assert [order[0] for order in broker.orders] == ["AAPL"]
    assert broker.orders[0][1] == pytest.approx(0.05)


def test_legacy_execute_buy_runs_the_hurdle_and_submits_a_limit_order(
    monkeypatch, tmp_path, capsys
) -> None:
    """The legacy direct-buy path is no longer a market-order back door."""
    ack_path, _ = _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99)
    )

    assert placed is True
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is True
    assert len(broker.intents) == 1
    assert broker.intents[0].order_style == "limit"
    assert breakdown["limit_price_buy"] == pytest.approx(broker.intents[0].limit_price)
    assert [order[0] for order in broker.orders] == ["AAPL"]
    # Submission truth is still recorded once.
    assert len(pd.read_csv(ack_path)) == 1


@pytest.mark.parametrize("quote", [None, _stale_quote()], ids=["missing", "stale"])
def test_hardened_buy_fails_closed_without_a_fresh_quote(
    monkeypatch, tmp_path, capsys, quote
) -> None:
    """I3: a missing/stale book is never "free" -- zero orders, named reason."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    if quote is None:
        broker.get_quote = lambda symbol: None
    else:
        broker.get_quote = lambda symbol: dict(quote)
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    execution._hardened_buy(
        broker, "AAPL", 100.0, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    expected_reason = "missing_quote" if quote is None else "stale_quote"
    assert expected_reason in breakdown["reasons"]
    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get(expected_reason) == 1


@pytest.mark.parametrize("path", ["hardened", "resize", "legacy"])
def test_every_buy_path_fails_closed_on_a_missing_quote(
    monkeypatch, tmp_path, capsys, path
) -> None:
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    broker.get_quote = lambda symbol: None
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})
    model = FakeModel(prob_up=0.99)

    if path == "hardened":
        execution._hardened_buy(
            broker, "AAPL", 100.0, ctx, prob_up=0.99, model=model
        )
    elif path == "resize":
        assert (
            execution._resize_buy(
                broker, "AAPL", 100.0, ctx, 5.0, mode="topup",
                is_fractionable=True, state={}, now=datetime.now(timezone.utc),
                model=model,
            )
            is False
        )
    else:
        assert execution._execute_buy(broker, "AAPL", 100.0, model=model) is False

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "missing_quote" in breakdown["reasons"]
    assert broker.orders == [] and broker.intents == []


def test_buy_without_a_declared_expected_return_fails_closed(
    monkeypatch, tmp_path, capsys
) -> None:
    """I1: no expected return => no entry, even with a perfect quote."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)

    class NoEvidenceModel:
        prob_up = 0.99

        def predict_up_proba(self, features_row):  # pragma: no cover - unused
            return self.prob_up

    assert execution._execute_buy(broker, "AAPL", 100.0, model=NoEvidenceModel()) is False
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "invalid_expected_return" in breakdown["reasons"]
    assert broker.orders == [] and broker.intents == []


def test_macro_overlay_hedge_fails_closed_when_its_edge_is_rejected(
    monkeypatch, tmp_path, capsys
) -> None:
    """The overlay submits NOTHING when the hedge's own net edge fails."""
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())
    broker = FakeBroker(held_qty=0.0)
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 4.0}})

    # A 2 bps book still costs 11 bps all-in, so a 5 bps claim nets negative.
    state = _risk_off_state(expected_edge_bps=5.0)
    decision = execution._apply_macro_hedge_overlay(
        "AAPL", broker, pass_ctx=ctx, macro_state=state
    )

    assert decision.allowed is False
    assert decision.submitted is False
    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.submitted == 0


def _no_quote_risk_off_state(**overrides) -> dict:
    """A CONFIRMED, fresh risk-off state that carries NO quote at all.

    The macro state is still the evidence source (it states the horizon, the ATR
    and the expected edge), but ``bid``/``ask``/``quote_age_seconds`` are absent
    -- the exact shape that used to refuse the overlay with ``missing_quote``
    and hand back ``breakdown=None``.
    """
    state = _risk_off_state(**overrides)
    for key in ("bid", "ask", "bid_price", "ask_price", "quote_age_seconds"):
        state.pop(key, None)
    return state


def test_a_refused_overlay_still_publishes_an_edge_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """SPEC-W2-04 I5 / F1 (0A-9): a refused overlay is still an EDGE DECISION.

    A confirmed risk-off state with NO quote used to return
    ``allowed=False reason=missing_quote breakdown=None`` and log nothing, so a
    post-mortem could not tell which evidence the overlay had been judged on
    (``[edge]`` count was 0). The refusal must now carry -- and print -- a
    refused ``EdgeBreakdown``, while still placing no order at all.
    """
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())
    broker = FakeBroker(held_qty=0.0)
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 4.0}})

    decision = execution._apply_macro_hedge_overlay(
        "AAPL", broker, pass_ctx=ctx, macro_state=_no_quote_risk_off_state()
    )

    assert decision.allowed is False
    assert decision.reason == "missing_quote"
    assert decision.breakdown is not None
    assert decision.breakdown.allowed is False
    assert "missing_quote" in decision.breakdown.reasons

    # I5: the verdict is PUBLISHED, in the same machine-readable shape every
    # other entry decision uses -- and it is the REFUSAL, not a passing hurdle.
    logged = _edge_log(capsys.readouterr().out, "AAPL")
    assert logged["allowed"] is False
    assert "missing_quote" in logged["reasons"]

    # ... and a refusal still submits nothing.
    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.submitted == 0


@pytest.mark.parametrize(
    "overrides",
    [
        # overlay flag OFF (handled below via the monkeypatch switch)
        {"flag_off": True},
        # no macro state at all
        {"state": None},
        # a non-confirmed state
        {"state": {"state": "NEUTRAL", "risk_off_confirmed": False}},
        # a stale confirmed state
        {
            "state": {
                "state": "RISK_OFF_CONFIRMED",
                "risk_off_confirmed": True,
                "as_of": datetime(2020, 3, 16, 15, 0, tzinfo=timezone.utc),
            }
        },
        # confirmed + fresh but NO quote
        {"state": "no_quote"},
    ],
)
def test_every_overlay_precondition_refusal_carries_a_breakdown(
    monkeypatch, overrides
) -> None:
    """F1 (0A-9): NO refusal path may hand back ``breakdown=None``.

    ``macro_overlay_preconditions`` refuses for an unused number of reasons
    (flag off, no/unconfirmed/stale state, missing quote, missing expected
    edge). Each one is an entry decision, so each must carry a refused
    ``EdgeBreakdown`` naming its reason -- never a bare ``(False, reason)``.
    """
    flag_off = bool(overrides.pop("flag_off", False))
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", not flag_off)
    state = overrides.pop("state", None)
    if state == "no_quote":
        state = _no_quote_risk_off_state()

    decision = execution.macro_overlay_preconditions(macro_state=state)

    assert decision.allowed is False
    assert decision.breakdown is not None
    assert decision.breakdown.allowed is False
    assert decision.reason in decision.breakdown.reasons


def test_no_market_buy_exists_in_the_execution_module() -> None:
    """SPEC-W2-04 I2 (structural): a market BUY does not exist at all.

    Exits/reductions keep ``submit_market_order(..., "sell")``; every buy must go
    through ``submit_order_intent`` with a limit price. Parsing the module makes
    a future "just this once" market entry impossible to slip in unnoticed.
    """
    source = (
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        + "/src/execution.py"
    )
    with open(source, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=source)

    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "submit_market_order":
            continue
        side = (
            node.args[2]
            if len(node.args) >= 3
            else next(
                (kw.value for kw in node.keywords if kw.arg == "side"), None
            )
        )
        is_sell = isinstance(side, ast.Constant) and side.value == "sell"
        if not is_sell:
            offenders.append(ast.unparse(node))

    assert offenders == [], (
        "every submit_market_order call in src/execution.py must be an explicit "
        f"sell (reduction); found: {offenders}"
    )


# ---------------------------------------------------------------------------
# Structural guard: the pivot helper is off the default path
# ---------------------------------------------------------------------------


def _referenced_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
    return names


def test_pivot_helper_not_imported_on_default_path() -> None:
    """AST: neither symbol path may reference the retired pivot helper."""
    source = (
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        + "/src/execution.py"
    )
    with open(source, "r", encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=source)

    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for name in ("process_symbol", "process_symbol_hardened"):
        assert name in functions, f"{name} missing from src/execution.py"
        referenced = _referenced_names(functions[name])
        assert "_pivot_to_hedge" not in referenced, (
            f"{name} must not reference the retired pivot helper"
        )
        # Not vacuous: the overlay helper IS reachable from the weak-sentiment
        # branch, it just cannot pivot without the explicit flag + macro state.
        assert "_apply_macro_hedge_overlay" in referenced or "_hardened_pivot" in referenced


# ---------------------------------------------------------------------------
# Negative / adversarial
# ---------------------------------------------------------------------------


def test_mixed_sentiment_report_only_weak_symbol_is_declined(monkeypatch, tmp_path) -> None:
    """One weak entry and one missing entry in the same report: per-symbol.

    The weak symbol is declined; the symbol absent from the report is still
    neutral-passed (I2) and buys its target directly.
    """
    _isolate_paths(monkeypatch, tmp_path)
    universe = _correlation_universe()
    universe["MSFT"] = universe["AAPL"].copy()
    _install_mock_fetch(monkeypatch, universe)

    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)
    report = {"AAPL": {"score": 4.0}}  # MSFT missing entirely

    weak_broker = FakeBroker(held_qty=0.0)
    execution.process_symbol("AAPL", model, weak_broker, report)
    assert weak_broker.orders == []

    neutral_broker = FakeBroker(held_qty=0.0)
    execution.process_symbol("MSFT", model, neutral_broker, report)
    assert [order[0] for order in neutral_broker.orders] == ["MSFT"]


@pytest.mark.parametrize("bad_value", ["0", "-1", "nan", "inf", "10.5", "abc"])
def test_sentiment_min_score_misconfigured_is_rejected(
    monkeypatch, bad_value
) -> None:
    """A disarmed/invalid sentiment veto must fail at config load."""
    monkeypatch.setenv("FINANCEBOT_SENTIMENT_MIN_SCORE", bad_value)
    try:
        with pytest.raises(ValueError):
            importlib.reload(config)
    finally:
        monkeypatch.delenv("FINANCEBOT_SENTIMENT_MIN_SCORE", raising=False)
        importlib.reload(config)
    assert config.SENTIMENT_MIN_SCORE == pytest.approx(5.0)


@pytest.mark.parametrize("value", [0.0, -3.0, float("nan"), float("inf"), 10.2])
def test_validate_sentiment_min_score_rejects_invalid_thresholds(value) -> None:
    with pytest.raises(ValueError):
        config.validate_sentiment_min_score(value)


def test_validate_sentiment_min_score_accepts_the_scale() -> None:
    for value in (0.5, 5.0, 10.0):
        assert config.validate_sentiment_min_score(value) == pytest.approx(value)


def test_macro_overlay_declines_when_inverse_etf_data_missing(
    monkeypatch, tmp_path
) -> None:
    """Overlay enabled but no inverse ETF has prices => decline, never blind-buy."""
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _isolate_paths(monkeypatch, tmp_path)

    # Only the target has data; every inverse ETF is empty -> no computable hedge.
    universe = {"AAPL": _correlation_universe()["AAPL"]}
    _install_mock_fetch(monkeypatch, universe)

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 3.0}},
        macro_state=_risk_off_state(),
    )

    assert broker.orders == []
    assert not (tmp_path / "trades_log.csv").exists()


def test_weak_sentiment_declines_when_no_hedge_data_and_overlay_off(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    _isolate_paths(monkeypatch, tmp_path)
    _install_mock_fetch(monkeypatch, {"AAPL": _correlation_universe()["AAPL"]})

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    execution.process_symbol("AAPL", model, broker, {"AAPL": {"score": 3.0}})

    assert broker.orders == []
    assert not os.path.exists(tmp_path / "trades_log.csv")


# ---------------------------------------------------------------------------
# Sub-task 0A-3 regressions: I1 (breakdown authority) + I6 (participation cap)
# ---------------------------------------------------------------------------


def _breakdown(symbol: str, price: float, *, urgency: float = 0.2):
    """A PASSING ``EdgeBreakdown`` for ``symbol`` on a 2 bps book at ``price``."""
    from src.edge import evaluate_net_edge

    half = 2.0 / 2.0 / 10_000.0
    return evaluate_net_edge(
        expected_return=0.02,
        horizon_days=1,
        reference_price=price,
        bid=price * (1.0 - half),
        ask=price * (1.0 + half),
        atr_bps=None,
        urgency=urgency,
        symbol=symbol,
        quote_age_seconds=0.0,
    )


def test_legacy_execute_buy_ignores_a_cross_symbol_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I1: another instrument's verdict cannot authorize this entry."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)  # fresh $100 book for ANY symbol
    foreign = _breakdown("MSFT", 50.0)
    assert foreign.allowed is True

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99), breakdown=foreign
    )

    out = capsys.readouterr().out
    assert placed is True
    # The foreign verdict is ADVISORY only and AAPL was evaluated on its own
    # book (the hurdle always runs live, whatever the caller supplied).
    assert "supplied edge breakdown" in out
    assert "symbol='MSFT'" in out
    fresh = _edge_log(out, "AAPL")
    assert fresh["symbol"] == "AAPL"
    assert fresh["allowed"] is True
    assert broker.intents[0].limit_price == pytest.approx(fresh["limit_price_buy"])
    # The foreign limit (49.99) must never reach the broker for a $100 entry.
    assert broker.intents[0].limit_price != pytest.approx(foreign.limit_price_buy)


def test_hardened_buy_ignores_a_cross_symbol_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I1: the hardened entry path applies the same ownership check."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})
    foreign = _breakdown("MSFT", 50.0)

    execution._hardened_buy(
        broker,
        "AAPL",
        100.0,
        ctx,
        prob_up=0.99,
        model=FakeModel(0.99),
        breakdown=foreign,
    )

    out = capsys.readouterr().out
    assert "supplied edge breakdown" in out
    assert "symbol='MSFT'" in out
    fresh = _edge_log(out, "AAPL")
    assert fresh["symbol"] == "AAPL"
    assert len(broker.intents) == 1
    assert broker.intents[0].limit_price == pytest.approx(fresh["limit_price_buy"])
    assert broker.intents[0].limit_price != pytest.approx(foreign.limit_price_buy)


def test_hardened_buy_ignores_a_same_symbol_breakdown_from_another_book(
    monkeypatch, tmp_path, capsys
) -> None:
    """I1: even a same-symbol verdict never replaces the live evaluation."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})
    # Same symbol, but a $50 book cannot price a $100 decision.
    mismatched = _breakdown("AAPL", 50.0)

    execution._hardened_buy(
        broker,
        "AAPL",
        100.0,
        ctx,
        prob_up=0.99,
        model=FakeModel(0.99),
        breakdown=mismatched,
    )

    out = capsys.readouterr().out
    assert "re-evaluating the live hurdle for AAPL" in out
    fresh = _edge_log(out, "AAPL")
    assert broker.intents[0].limit_price == pytest.approx(fresh["limit_price_buy"])
    assert broker.intents[0].limit_price != pytest.approx(mismatched.limit_price_buy)


def test_hardened_buy_never_reuses_a_matching_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I1 (0A-4a): a MATCHING supplied breakdown is still only advisory.

    The order is priced and authorized by the LIVE verdict against the current
    quote, never by the verdict the caller carried in -- otherwise a stale or
    replayed ``EdgeBreakdown`` would buy at prices the book no longer shows.
    """
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})
    matching = _breakdown("AAPL", 100.0, urgency=1.0)  # marketable -> 100.01

    execution._hardened_buy(
        broker,
        "AAPL",
        100.0,
        ctx,
        prob_up=0.99,
        model=FakeModel(0.99),
        breakdown=matching,
    )

    out = capsys.readouterr().out
    # The hurdle ran live (its own ``[edge]`` line) and shaped the order.
    fresh = _edge_log(out, "AAPL")
    assert matching.urgency == pytest.approx(1.0)
    assert fresh["urgency"] == pytest.approx(0.0)  # the live entry urgency
    assert len(broker.intents) == 1
    assert broker.intents[0].limit_price == pytest.approx(fresh["limit_price_buy"])
    assert broker.intents[0].limit_price != pytest.approx(matching.limit_price_buy)


def test_an_allowed_breakdown_cannot_authorize_an_entry_with_no_quote(
    monkeypatch, tmp_path
) -> None:
    """I1 (0A-4a): no current quote => no order, however green the breakdown."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0, quote={"bid": None, "ask": None})
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})
    green = _breakdown("AAPL", 100.0)
    assert green.allowed is True and green.limit_price_buy is not None

    execution._hardened_buy(
        broker,
        "AAPL",
        100.0,
        ctx,
        prob_up=0.99,
        model=FakeModel(0.99),
        breakdown=green,
    )

    assert broker.intents == [] and broker.orders == []
    assert ctx.telemetry.skipped.get("missing_quote") == 1


def _tiny_volume_bars(series: pd.DataFrame, *, volume: float) -> pd.DataFrame:
    """``series`` with the LATEST bar's volume replaced by ``volume``."""
    bars = series.copy()
    bars.loc[bars.index[-1], "volume"] = float(volume)
    return bars


def test_execute_buy_caps_quantity_by_the_bar_volume(monkeypatch, tmp_path) -> None:
    """I6: a tiny traded volume caps the order at ``MAX_PARTICIPATION_PCT``."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    broker.is_fractionable = lambda symbol: True
    bars = _tiny_volume_bars(_correlation_universe()["AAPL"], volume=1.0)
    # $5 cap at $100 == 0.05 shares, but a 1-share bar only absorbs 2% (0.02).
    uncapped_qty = config.MAX_POSITION_SIZE / 100.0
    capped_qty = 1.0 * config.MAX_PARTICIPATION_PCT
    assert capped_qty < uncapped_qty

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99), bars=bars
    )

    assert placed is True
    assert len(broker.orders) == 1
    assert broker.orders[0][1] == pytest.approx(capped_qty)


def test_hardened_buy_caps_quantity_by_the_bar_volume(monkeypatch, tmp_path) -> None:
    """I6: the hardened path pays the same liquidity cap (own bar fetch)."""
    _isolate_paths(monkeypatch, tmp_path)
    bars = _tiny_volume_bars(_correlation_universe()["AAPL"], volume=1.0)
    monkeypatch.setattr(
        execution, "fetch_bars", lambda symbol, lookback_days: bars
    )
    broker = FakeBroker(held_qty=0.0)
    broker.is_fractionable = lambda symbol: True
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    execution._hardened_buy(
        broker, "AAPL", 100.0, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    assert len(broker.orders) == 1
    assert broker.orders[0][1] == pytest.approx(1.0 * config.MAX_PARTICIPATION_PCT)


def test_hardened_buy_refuses_when_the_participation_cap_floors_to_zero(
    monkeypatch, tmp_path
) -> None:
    """A non-fractionable venue cannot trade the capped remainder: refuse."""
    _isolate_paths(monkeypatch, tmp_path)
    bars = _tiny_volume_bars(_correlation_universe()["AAPL"], volume=1.0)
    monkeypatch.setattr(
        execution, "fetch_bars", lambda symbol, lookback_days: bars
    )
    # A book that actually prices this $2.50 share: with a mismatched ($100)
    # book the entry is (correctly) sized against a limit 40x the reference and
    # refused before sizing -- which would test the wrong gate.
    broker = FakeBroker(
        held_qty=0.0,
        quote={"bid": 2.4999, "ask": 2.5001, "quote_age_seconds": 0.0},
    )
    broker.is_fractionable = lambda symbol: False
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    # $2.50 a share: one whole share fits the $5 budget (2 shares), so sizing
    # succeeds and the PARTICIPATION cap (2% of a 1-share bar == 0.02) is what
    # floors the order to zero.
    execution._hardened_buy(
        broker, "AAPL", 2.5, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("participation_cap_zero") == 1


# ---------------------------------------------------------------------------
# Sub-task 0A-4a: a future stamp is never fresh, and a zero-volume bar is a
# HARD zero (no liquidity), not "volume unknown"
# ---------------------------------------------------------------------------


def _quote_stamped(offset_seconds: float) -> dict:
    """A $100 book stamped ``offset_seconds`` from NOW (negative = past)."""
    return {
        "bid": 99.99,
        "ask": 100.01,
        "timestamp": datetime.now(timezone.utc) + timedelta(seconds=offset_seconds),
    }


def test_quote_age_is_never_clamped_for_a_future_timestamp() -> None:
    """I3 (0A-4a): no 1-second forgiveness for a future-dated quote."""
    now = datetime.now(timezone.utc)

    # Even a sub-second future stamp is negative, not "0.0 seconds old".
    assert execution._timestamp_age_seconds(
        now, now + timedelta(microseconds=500)
    ) == pytest.approx(-0.0005, abs=1e-6)
    assert execution._timestamp_age_seconds(
        now, now + timedelta(seconds=0.5)
    ) == pytest.approx(-0.5)
    # A genuinely older stamp is a plain positive age.
    assert execution._timestamp_age_seconds(
        now, now - timedelta(seconds=30)
    ) == pytest.approx(30.0)


def test_future_dated_quote_is_rejected_as_stale(monkeypatch, tmp_path, capsys) -> None:
    """An entry cannot be authorized by a book stamped ahead of the clock."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0, quote=_quote_stamped(+2.0))

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99)
    )

    out = capsys.readouterr().out
    assert placed is False
    assert broker.intents == [] and broker.orders == []
    fresh = _edge_log(out, "AAPL")
    assert fresh["quote_age_seconds"] < 0.0
    assert "stale_quote" in fresh["reasons"]
    assert fresh["allowed"] is False


def test_one_second_old_quote_is_still_fresh(monkeypatch, tmp_path) -> None:
    """The rejection is about the SIGN of the age, not about being strict."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0, quote=_quote_stamped(-5.0))

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99)
    )

    assert placed is True
    assert len(broker.intents) == 1


def test_a_zero_volume_bar_caps_the_order_to_zero(monkeypatch, tmp_path) -> None:
    """I6 (0A-4a): zero traded volume cannot absorb an order -- refuse it."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    broker.is_fractionable = lambda symbol: True
    bars = _tiny_volume_bars(_correlation_universe()["AAPL"], volume=0.0)

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99), bars=bars
    )

    assert placed is False
    assert broker.intents == [] and broker.orders == []


def test_a_zero_volume_bar_blocks_the_hardened_entry(monkeypatch, tmp_path) -> None:
    """Same rule on the hardened path: named refusal, never a silent full size."""
    _isolate_paths(monkeypatch, tmp_path)
    bars = _tiny_volume_bars(_correlation_universe()["AAPL"], volume=0.0)
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: bars)
    broker = FakeBroker(held_qty=0.0)
    broker.is_fractionable = lambda symbol: True
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    execution._hardened_buy(
        broker, "AAPL", 100.0, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("participation_cap_zero") == 1


def test_unreported_volume_is_still_uncapped(monkeypatch, tmp_path) -> None:
    """Unknown volume is not zero volume: absence of data stays uncapped."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)
    broker.is_fractionable = lambda symbol: True
    bars = _correlation_universe()["AAPL"].drop(columns=["volume"])

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99), bars=bars
    )

    assert placed is True
    assert broker.orders[0][1] == pytest.approx(config.MAX_POSITION_SIZE / 100.0)


# ---------------------------------------------------------------------------
# Sub-task 0A-5 (I3): both quote-age legs are evaluated, worst wins
# ---------------------------------------------------------------------------


def test_quote_age_evaluates_the_stated_age_AND_the_timestamp() -> None:
    """I3: a flattering age field can neither hide nor rescue a bad stamp.

    ``_quote_age_seconds`` returned the explicit ``quote_age_seconds`` without
    ever looking at ``quote_timestamp``, so a source that said ``0.0`` while
    carrying a 2-hour-old stamp priced an entry off a stale book -- and a
    negative (future-dated / forged) stated age was rescued by a fresh stamp.
    """
    now = datetime.now(timezone.utc)

    # Both legs present and fresh: the WORST (older) of the two wins.
    assert execution._quote_age_seconds(
        {"quote_age_seconds": 5.0, "timestamp": now - timedelta(seconds=1)}, now
    ) == pytest.approx(5.0)
    assert execution._quote_age_seconds(
        {"quote_age_seconds": 5.0, "timestamp": now - timedelta(seconds=30)}, now
    ) == pytest.approx(30.0, abs=1.0)

    # A flattering 0.0 age cannot launder an old stamp.
    stale = execution._quote_age_seconds(
        {"quote_age_seconds": 0.0, "timestamp": now - timedelta(hours=2)}, now
    )
    assert stale is not None and stale > float(config.MAX_DATA_STALENESS_SECONDS)

    # A negative stated age is not rescued by a fresh timestamp.
    negative = execution._quote_age_seconds(
        {"quote_age_seconds": -30.0, "timestamp": now - timedelta(seconds=5)}, now
    )
    assert negative is not None and negative < 0.0

    # ... and the reverse: a future stamp is not rescued by a 0.0 age.
    future = execution._quote_age_seconds(
        {"quote_age_seconds": 0.0, "timestamp": now + timedelta(seconds=30)}, now
    )
    assert future is not None and future < 0.0

    # A stated but non-finite age is unprovable, never "no age stated".
    assert (
        execution._quote_age_seconds({"quote_age_seconds": float("nan")}, now)
        is None
    )
    assert execution._quote_age_seconds({"quote_age_seconds": float("inf")}, now) is None


def test_a_quote_with_a_fresh_age_and_an_old_stamp_is_refused(
    monkeypatch, tmp_path, capsys
) -> None:
    """I3 end-to-end: the entry is refused as ``stale_quote`` and named."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(
        held_qty=0.0,
        quote={
            "bid": 99.99,
            "ask": 100.01,
            "quote_age_seconds": 0.0,
            "timestamp": datetime.now(timezone.utc) - timedelta(hours=2),
        },
    )

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99)
    )

    assert placed is False
    assert broker.orders == [] and broker.intents == []
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "stale_quote" in breakdown["reasons"]
    assert breakdown["quote_age_seconds"] > float(config.MAX_DATA_STALENESS_SECONDS)


# ---------------------------------------------------------------------------
# Sub-task 0A-6 (I3/I5): a malformed stamp is unprovable, and an early refusal
# is still a full EdgeBreakdown decision
# ---------------------------------------------------------------------------


def test_quote_age_never_trusts_a_zero_age_over_a_malformed_stamp() -> None:
    """I3: a stated ``0.0`` age cannot launder a present-but-invalid timestamp.

    Freshness must be PROVEN: an ``"invalid"``/naive/non-datetime stamp is
    unprovable evidence, so the age is ``None`` (-> ``stale_quote``) even when
    the caller also claims the book is 0 seconds old.
    """
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    for bad in ("invalid", datetime(2026, 6, 1), "", 12_345):
        assert (
            execution._quote_age_seconds(
                {"quote_age_seconds": 0.0, "timestamp": bad}, now
            )
            is None
        ), bad

    # The SAME evidence with a parseable stamp still resolves normally.
    assert execution._quote_age_seconds(
        {"quote_age_seconds": 0.0, "timestamp": now.isoformat()}, now
    ) == pytest.approx(0.0)


def test_a_malformed_quote_timestamp_fails_closed_with_a_zero_age(
    monkeypatch, tmp_path, capsys
) -> None:
    """I3 (end-to-end): a malformed stamp is refused as ``stale_quote``."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(
        held_qty=0.0,
        quote={
            "bid": 99.99,
            "ask": 100.01,
            "quote_age_seconds": 0.0,
            "timestamp": "invalid",
        },
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    execution._hardened_buy(
        broker, "AAPL", 100.0, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "stale_quote" in breakdown["reasons"]
    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("stale_quote") == 1


def test_quote_age_checks_every_timestamp_alias_on_a_source() -> None:
    """I3 (0A-8): ALL timestamp aliases are evidence, not just the first one.

    ``_evidence_read`` returned the FIRST matching alias, so a quote dict that
    stated a fresh ``quote_timestamp`` alongside an ancient ``timestamp`` (and a
    flattering ``quote_age_seconds=0.0``) only ever had its fresh stamp aged --
    the ancient one was invisible and a stale book priced an entry as fresh.
    Every present alias is now parsed and aged, the stalest one governs, and a
    future-dated alias still vetoes the whole source.
    """
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    ancient = now - timedelta(hours=2)
    stale_age = float(config.MAX_DATA_STALENESS_SECONDS)

    # The exact reviewer probe: fresh quote_timestamp + ancient timestamp.
    both = execution._quote_age_seconds(
        {
            "quote_timestamp": now,
            "timestamp": ancient,
            "quote_age_seconds": 0.0,
        },
        now,
    )
    assert both is not None and both > stale_age
    assert both == pytest.approx((now - ancient).total_seconds())

    # EVERY alias is checked, whichever one carries the ancient stamp.
    for name in (
        "quote_timestamp",
        "quote_as_of",
        "quote_ts",
        "timestamp",
        "as_of",
        "ts",
    ):
        aged = execution._quote_age_seconds(
            {**{"quote_timestamp": now}, name: ancient, "quote_age_seconds": 0.0},
            now,
        )
        assert aged is not None and aged > stale_age, name

    # A future-dated secondary alias keeps its negative age (fail closed).
    future = execution._quote_age_seconds(
        {"quote_timestamp": now, "timestamp": now + timedelta(seconds=30)}, now
    )
    assert future is not None and future < 0.0

    # A malformed secondary alias is unprovable, even next to a fresh stamp.
    assert (
        execution._quote_age_seconds(
            {"quote_timestamp": now, "ts": "invalid"}, now
        )
        is None
    )

    # All aliases fresh: the source stays fresh (the fix is not a blanket refusal).
    assert execution._quote_age_seconds(
        {
            "quote_timestamp": now,
            "quote_ts": now,
            "timestamp": now,
            "quote_age_seconds": 0.0,
        },
        now,
    ) == pytest.approx(0.0)


def test_a_contradictory_duplicate_stamp_is_refused_end_to_end(
    monkeypatch, tmp_path, capsys
) -> None:
    """I3 (0A-8) end-to-end: the entry is refused as ``stale_quote``.

    The broker's book says ``quote_age_seconds=0.0`` and carries a fresh
    ``quote_timestamp`` -- but also a two-hour-old ``timestamp``. The entry must
    be refused and the refusal named in the logged ``EdgeBreakdown``.
    """
    _isolate_paths(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    broker = FakeBroker(
        held_qty=0.0,
        quote={
            "bid": 99.99,
            "ask": 100.01,
            "quote_age_seconds": 0.0,
            "quote_timestamp": now,
            "timestamp": now - timedelta(hours=2),
        },
    )

    placed = execution._execute_buy(
        broker, "AAPL", 100.0, model=FakeModel(prob_up=0.99)
    )

    assert placed is False
    assert broker.orders == [] and broker.intents == []
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "stale_quote" in breakdown["reasons"]
    assert breakdown["quote_age_seconds"] > float(config.MAX_DATA_STALENESS_SECONDS)


def test_the_overlay_checks_every_timestamp_alias_on_its_quote(
    monkeypatch, tmp_path
) -> None:
    """I3 (0A-8): the macro overlay's quote is aged by ALL its stamps too.

    The overlay is the only route to inverse-ETF exposure, so a fresh-looking
    stamp must not hide an ancient one on the same quote object.
    """
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    now = datetime.now(timezone.utc)
    fresh_quote = {
        "bid": 99.99,
        "ask": 100.01,
        "quote_age_seconds": 0.0,
        "quote_timestamp": now,
        "atr_bps": 0.0,
        "horizon_days": 1,
    }

    control = execution.macro_overlay_preconditions(
        macro_state=_risk_off_state(),
        quote=dict(fresh_quote),
        expected_edge_bps=50.0,
        now=now,
    )
    assert control.allowed is True, control.reason

    # A fresh ``quote_timestamp`` next to an ancient ``timestamp``.
    contradicted = execution.macro_overlay_preconditions(
        macro_state=_risk_off_state(),
        quote={**fresh_quote, "timestamp": now - timedelta(hours=2)},
        expected_edge_bps=50.0,
        now=now,
    )
    assert contradicted.allowed is False
    assert contradicted.reason == "stale_quote"

    # ... and the same contradiction via the macro state's own specific aliases.
    state_contradicted = execution.macro_overlay_preconditions(
        macro_state=_risk_off_state(
            quote_as_of=now - timedelta(hours=2),
        ),
        expected_edge_bps=50.0,
        now=now,
    )
    assert state_contradicted.allowed is False
    assert state_contradicted.reason == "stale_quote"


def test_early_hardened_buy_refusal_still_logs_an_edge_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I5: ``already_long`` is an entry decision, not a bare skip line."""
    _isolate_paths(monkeypatch, tmp_path)
    # Crypto spot execution is retired by default, so this is refused BEFORE
    # the hurdle (the early-refusal path under test).
    broker = FakeBroker(held_qty=0.0)
    ctx = _pass_ctx(sentiment={"BTC/USD": {"score": 8.0}}, active=("BTC/USD",))

    execution._hardened_buy(
        broker, "BTC/USD", 100.0, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    breakdown = _edge_log(capsys.readouterr().out, "BTC/USD")
    assert breakdown["symbol"] == "BTC/USD"
    assert breakdown["allowed"] is False
    assert "crypto_spot_disabled" in breakdown["reasons"]
    # The measured market diagnostics are kept alongside the refusal reason.
    assert isinstance(breakdown["all_in_cost_bps"], float)
    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("crypto_spot_disabled") == 1


def test_early_legacy_buy_refusal_still_logs_an_edge_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I5: the legacy path publishes the same reconstructible verdict."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=0.0)

    assert (
        execution._execute_buy(
            broker, "AAPL", 0.0, model=FakeModel(prob_up=0.99)
        )
        is False
    )

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "invalid_price" in breakdown["reasons"]
    assert broker.orders == [] and broker.intents == []


def test_early_resize_buy_refusal_still_logs_an_edge_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I5: the Gardener top-up publishes the same early-refusal verdict."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(held_qty=1.0)
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    assert (
        execution._resize_buy(
            broker,
            "AAPL",
            0.0,  # invalid price -> refused BEFORE the hurdle
            ctx,
            5.0,
            mode="topup",
            is_fractionable=True,
            state={},
            now=datetime.now(timezone.utc),
            model=FakeModel(0.99),
        )
        is False
    )

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "invalid_price" in breakdown["reasons"]
    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("invalid_price") == 1


# ---------------------------------------------------------------------------
# Sub-task 0B-12 (SPEC-W2-04 I2, SPEC-W2-05 I1/I5): a failed SUBMISSION is an
# edge decision too, and the cash commitment is the FULL limit notional
# ---------------------------------------------------------------------------


class _NoAckBroker(FakeBroker):
    """Venue double that CLEANLY refuses the order (no id, no ambiguity)."""

    def submit_order_intent(self, intent, client_order_id: str):
        assert intent.order_style == "limit"
        self.intents.append(intent)
        return None


class _RaisingBroker(FakeBroker):
    """Venue double whose submission RAISES (a venue timeout after acceptance)."""

    def submit_order_intent(self, intent, client_order_id: str):
        assert intent.order_style == "limit"
        self.intents.append(intent)
        raise TimeoutError("venue timeout after acceptance")


def _call_entry_path(path, broker, ctx, model):
    """Drive one entry path and return its boolean outcome."""
    if path == "hardened":
        execution._hardened_buy(
            broker, "AAPL", 100.0, ctx, prob_up=0.99, model=model
        )
        return None
    if path == "resize":
        return execution._resize_buy(
            broker,
            "AAPL",
            100.0,
            ctx,
            5.0,
            mode="topup",
            is_fractionable=True,
            state={},
            now=datetime.now(timezone.utc),
            model=model,
        )
    return execution._execute_buy(broker, "AAPL", 100.0, model=model)


@pytest.mark.parametrize("path", ["hardened", "resize", "legacy"])
def test_a_cleanly_refused_submission_logs_a_refused_edge_breakdown(
    monkeypatch, tmp_path, capsys, path
) -> None:
    """SPEC-W2-05 I5: an unacknowledged order still publishes its verdict.

    ``_submit_entry_limit`` returning ``False`` used to end the buy silently, so
    the LAST ``[edge]`` record of the pass still said ``allowed=True`` while no
    order existed -- a post-mortem could not tell the entry was refused.
    """
    _isolate_paths(monkeypatch, tmp_path)
    broker = _NoAckBroker(
        held_qty=0.0, quote={"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0.0}
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    assert _call_entry_path(path, broker, ctx, FakeModel(0.99)) in (None, False)

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "broker_submission_rejected" in breakdown["reasons"]
    assert broker.orders == []
    # The order really was shaped and attempted: only the venue said no.
    assert len(broker.intents) == 1
    # A clean refusal commits NO cash (nothing reached the venue).
    if path != "legacy":  # the legacy path has no pass telemetry to reserve into
        assert ctx.telemetry.submitted_buy_notional == 0.0
        assert "AAPL" not in ctx.ledger.symbol_worst


@pytest.mark.parametrize("path", ["hardened", "resize", "legacy"])
def test_a_raising_submission_is_logged_as_ambiguous(
    monkeypatch, tmp_path, capsys, path
) -> None:
    """SPEC-W2-05 I1/I5: a raise may mean the order is LIVE -- say so.

    ``_submit_entry_limit`` swallowed the exception, which looked exactly like a
    clean refusal: the cash commitment was released AND the log named the wrong
    reason. The adapter's raise now marks the submission ambiguous and the full
    ``qty * max(price, limit_price)`` commitment stays reserved.
    """
    _isolate_paths(monkeypatch, tmp_path)
    # A book ABOVE the reference price: the limit (and so the commitment) is too.
    broker = _RaisingBroker(
        held_qty=0.0, quote={"bid": 100.99, "ask": 101.01, "quote_age_seconds": 0.0}
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    _call_entry_path(path, broker, ctx, FakeModel(0.99))

    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "broker_submission_ambiguous" in breakdown["reasons"]
    assert broker.orders == []
    (intent,) = broker.intents
    # The possibly-LIVE clip keeps its FULL limit commitment (I1/I2).
    if path != "legacy":  # the legacy path has no pass telemetry to reserve into
        full_notional = intent.quantity * float(intent.limit_price)
        assert full_notional > intent.quantity * 100.0
        assert ctx.telemetry.submitted_buy_notional == pytest.approx(full_notional)
        assert ctx.ledger.symbol_worst["AAPL"] == pytest.approx(full_notional)


def test_hardened_buy_reserves_the_full_limit_notional(
    monkeypatch, tmp_path, capsys
) -> None:
    """SPEC-W2-04 I2: the commitment is ``qty * max(price, limit_price)``.

    Sizing against the reference price alone reserved less than a marketable
    limit above it could actually spend, so the treasury sweep could rotate cash
    the entry still needed.
    """
    _isolate_paths(monkeypatch, tmp_path)
    # A book ABOVE the reference price: the passive limit lands above it too.
    broker = FakeBroker(
        held_qty=0.0, quote={"bid": 100.99, "ask": 101.01, "quote_age_seconds": 0.0}
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    execution._hardened_buy(
        broker, "AAPL", 100.0, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    (intent,) = broker.intents
    assert intent.limit_price is not None and intent.limit_price > 100.0
    full_notional = intent.quantity * intent.limit_price
    assert ctx.ledger.symbol_worst["AAPL"] == pytest.approx(full_notional)
    assert ctx.telemetry.submitted_buy_notional == pytest.approx(full_notional)
    # Strictly MORE than the reference-price notional it used to reserve.
    assert full_notional > intent.quantity * 100.0


def test_resize_buy_reserves_the_full_limit_notional(
    monkeypatch, tmp_path, capsys
) -> None:
    """SPEC-W2-04 I2: a Gardener top-up commits its full limit notional too."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = FakeBroker(
        held_qty=1.0, quote={"bid": 100.99, "ask": 101.01, "quote_age_seconds": 0.0}
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    assert (
        execution._resize_buy(
            broker,
            "AAPL",
            100.0,
            ctx,
            5.0,
            mode="topup",
            is_fractionable=True,
            state={},
            now=datetime.now(timezone.utc),
            model=FakeModel(0.99),
        )
        is True
    )

    (intent,) = broker.intents
    assert intent.limit_price is not None and intent.limit_price > 100.0
    full_notional = intent.quantity * intent.limit_price
    assert ctx.ledger.symbol_worst["AAPL"] == pytest.approx(full_notional)
    assert ctx.telemetry.submitted_buy_notional == pytest.approx(full_notional)
    assert full_notional > intent.quantity * 100.0


# ---------------------------------------------------------------------------
# Sub-task 0A-7 (I5): a SELL is an edge decision too, and every early buy
# refusal publishes a reconstructible EdgeBreakdown
# ---------------------------------------------------------------------------


def test_legacy_sell_logs_a_reduction_breakdown(monkeypatch, tmp_path, capsys) -> None:
    """I5 (0A-7): the legacy exit records its verdict and still sells.

    A reduction is never gated (I4), so the log must never change the outcome: a
    post-mortem needs the record, not a veto.
    """
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(
        execution, "fetch_bars", lambda symbol, lookback_days: _correlation_universe()["AAPL"]
    )
    broker = FakeBroker(held_qty=3.0)

    execution.process_symbol("AAPL", FakeModel(0.99 - 1.0), broker, {"AAPL": {"score": 8.0}})

    # The sell happened regardless of the verdict.
    assert broker.orders == [("AAPL", 3.0, "sell")]
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is True
    assert breakdown["order_style"] == "market"
    assert "reduce_only" in breakdown["reasons"]
    assert "exit_reduction" in breakdown["reasons"]


def test_hardened_sell_logs_a_reduction_breakdown(monkeypatch, capsys) -> None:
    """I5 (0A-7): ``_hardened_sell`` publishes the same exit record."""
    ctx = _hardened_ctx(snapshot=_hardened_snap(positions=[_hardened_pos("AAPL")]))
    broker = _HardenedBroker()

    execution._hardened_sell(broker, "AAPL", 100.0, ctx)

    assert broker.orders == [("AAPL", 1.0, "sell")]
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is True
    assert breakdown["order_style"] == "market"
    assert "reduce_only" in breakdown["reasons"]
    assert "exit_reduction" in breakdown["reasons"]


def test_gardener_resize_sell_logs_a_reduction_breakdown(monkeypatch, capsys) -> None:
    """I5 (0A-7): a Gardener trim/crumb sweep is a reduction and is recorded."""
    ctx = _hardened_ctx(snapshot=_hardened_snap(positions=[_hardened_pos("AAPL")]))
    broker = _HardenedBroker()

    submitted = execution._resize_sell(
        broker,
        "AAPL",
        100.0,
        ctx,
        0.4,
        mode="trim",
        state={},
        now=datetime.now(timezone.utc),
    )

    assert submitted is True
    assert broker.orders == [("AAPL", 0.4, "sell")]
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is True
    assert breakdown["order_style"] == "market"
    assert "reduce_only" in breakdown["reasons"]
    assert "exit_reduction" in breakdown["reasons"]


def test_hardened_non_target_buy_refusal_logs_an_edge_breakdown(
    monkeypatch, capsys
) -> None:
    """I5 (0A-7): ``non_target_no_increase`` is a decision, not a bare skip."""
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _hardened_bars())
    broker = _HardenedBroker()
    ctx = _hardened_ctx(active=("AAPL",))

    execution.process_symbol_hardened("MSFT", _HardenedModel(0.99), broker, ctx)

    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("non_target_no_increase") == 1
    breakdown = _edge_log(capsys.readouterr().out, "MSFT")
    assert breakdown["allowed"] is False
    assert "non_target_no_increase" in breakdown["reasons"]


def test_hardened_crypto_buy_refusal_logs_an_edge_breakdown(
    monkeypatch, capsys
) -> None:
    """I5 (0A-7): the FBOT-03b crypto refusal publishes its verdict too."""
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _hardened_bars())
    broker = _HardenedBroker()
    ctx = _hardened_ctx(active=("BTC/USD",))

    execution.process_symbol_hardened("BTC/USD", _HardenedModel(0.99), broker, ctx)

    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("crypto_spot_disabled") == 1
    breakdown = _edge_log(capsys.readouterr().out, "BTC/USD")
    assert breakdown["allowed"] is False
    assert "crypto_spot_disabled" in breakdown["reasons"]


def test_hardened_reentry_blocked_buy_refusal_logs_an_edge_breakdown(
    monkeypatch, capsys
) -> None:
    """I5 (0A-7): a strategist re-entry block is recorded, not silent."""
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _hardened_bars())
    monkeypatch.setattr(execution, "_reentry_negotiation_ok", lambda *a, **kw: False)
    broker = _HardenedBroker()
    ctx = _hardened_ctx(active=("AAPL",), sentiment={"AAPL": {"score": 8.0}})

    execution.process_symbol_hardened("AAPL", _HardenedModel(0.99), broker, ctx)

    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("strategist_reentry_blocked") == 1
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "strategist_reentry_blocked" in breakdown["reasons"]


def test_hardened_weak_sentiment_refusal_logs_an_edge_breakdown(
    monkeypatch, capsys
) -> None:
    """I5 (0A-7): the sentiment VETO publishes its verdict on the hardened path."""
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _hardened_bars())
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    broker = _HardenedBroker()
    ctx = _hardened_ctx(active=("AAPL",), sentiment={"AAPL": {"score": 3.0}})

    execution.process_symbol_hardened("AAPL", _HardenedModel(0.99), broker, ctx)

    assert broker.orders == [] and broker.intents == []
    assert ctx.telemetry.skipped.get("declined_weak_sentiment") == 1
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "declined_weak_sentiment" in breakdown["reasons"]


def test_legacy_crypto_buy_refusal_logs_an_edge_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I5 (0A-7): the legacy FBOT-03b refusal publishes the same verdict."""
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(
        execution, "fetch_bars", lambda symbol, lookback_days: _correlation_universe()["AAPL"]
    )
    broker = FakeBroker(held_qty=0.0)

    execution.process_symbol(
        "BTC/USD", FakeModel(prob_up=0.99), broker, {"BTC/USD": {"score": 8.0}}
    )

    assert broker.orders == [] and broker.intents == []
    breakdown = _edge_log(capsys.readouterr().out, "BTC/USD")
    assert breakdown["symbol"] == "BTC/USD"
    assert breakdown["allowed"] is False
    assert "crypto_spot_disabled" in breakdown["reasons"]


def test_legacy_weak_sentiment_refusal_logs_an_edge_breakdown(
    monkeypatch, tmp_path, capsys
) -> None:
    """I5 (0A-7): the legacy sentiment veto is recorded too."""
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    monkeypatch.setattr(
        execution, "fetch_bars", lambda symbol, lookback_days: _correlation_universe()["AAPL"]
    )
    broker = FakeBroker(held_qty=0.0)

    execution.process_symbol(
        "AAPL", FakeModel(prob_up=0.99), broker, {"AAPL": {"score": 3.0}}
    )

    assert broker.orders == [] and broker.intents == []
    breakdown = _edge_log(capsys.readouterr().out, "AAPL")
    assert breakdown["allowed"] is False
    assert "declined_weak_sentiment" in breakdown["reasons"]


# ---------------------------------------------------------------------------
# Sub-task 0B-11 (SPEC-W2-05): every stated-age alias, ambiguous-buy reserve
# ---------------------------------------------------------------------------


def test_every_stated_quote_age_alias_is_evidence() -> None:
    """SPEC-W2-05: ``{"quote_age_seconds": 0, "age_seconds": 7200}`` is 7,200s.

    ``_evidence_read`` returned the FIRST matching stated-age alias, so a source
    that stated a flattering ``0.0`` next to an honest ``age_seconds=7200`` was
    charged 0s and an hour-old book priced a fresh entry. EVERY present alias is
    now evidence, the stalest one governs, and a present-but-non-finite alias is
    an unprovable claim (``None`` -> ``stale_quote``).
    """
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    stale_age = float(config.MAX_DATA_STALENESS_SECONDS)

    contradictory = {"quote_age_seconds": 0.0, "age_seconds": 7200.0}
    age = execution._quote_age_seconds(contradictory, now)
    assert age == pytest.approx(7200.0)
    assert age > stale_age

    # Alias ORDER is irrelevant: the honest leg wins either way.
    assert execution._quote_age_seconds(
        {"age_seconds": 7200.0, "quote_age_seconds": 0.0}, now
    ) == pytest.approx(7200.0)

    # A negative leg still vetoes the whole source (fail closed).
    negative = execution._quote_age_seconds(
        {"quote_age_seconds": -5.0, "age_seconds": 7200.0}, now
    )
    assert negative is not None and negative < 0.0

    # A present-but-non-finite secondary alias is unprovable, never "not stated".
    assert (
        execution._quote_age_seconds(
            {"quote_age_seconds": 0.0, "age_seconds": float("nan")}, now
        )
        is None
    )

    # Both legs fresh stays fresh: this is not a blanket refusal.
    assert execution._quote_age_seconds(
        {"quote_age_seconds": 0.0, "age_seconds": 1.0}, now
    ) == pytest.approx(1.0)


def test_the_overlay_hurdle_rejects_a_contradictory_stated_age_alias() -> None:
    """SPEC-W2-05 end-to-end: the overlay hedge is refused as ``stale_quote``."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    breakdown, reason = execution._overlay_edge_breakdown(
        macro_state=None,
        pass_ctx=None,
        quote={
            "bid": 99.99,
            "ask": 100.01,
            "horizon_days": 1,
            "quote_age_seconds": 0,
            "age_seconds": 7200,
        },
        expected_edge_bps=200.0,
        symbol="SH",
        now=now,
    )
    assert reason == "stale_quote"
    assert breakdown is not None and breakdown.allowed is False
    # The audit record names the HONEST 7,200s age, not the flattering 0.0.
    assert breakdown.quote_age_seconds == pytest.approx(7200.0)

    # Control: the same book with two FRESH stated ages still clears the hurdle.
    breakdown, reason = execution._overlay_edge_breakdown(
        macro_state=None,
        pass_ctx=None,
        quote={
            "bid": 99.99,
            "ask": 100.01,
            "horizon_days": 1,
            "quote_age_seconds": 0.0,
            "age_seconds": 1.0,
        },
        expected_edge_bps=200.0,
        symbol="SH",
        now=now,
    )
    assert reason is None
    assert breakdown is not None and breakdown.allowed is True


class _TimingOutBroker(FakeBroker):
    """A venue that times out AFTER accepting: no id comes back, order may be LIVE.

    Mirrors ``Broker.submit_order_intent``: the adapter records the ambiguity and
    returns ``None``, which is indistinguishable from a clean local refusal.
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._last_submit_ambiguous = False

    def submit_order_intent(self, intent, client_order_id: str):
        self.intents.append(intent)
        self._last_submit_ambiguous = True
        return None


def test_an_ambiguous_hardened_buy_keeps_its_cash_commitment(
    monkeypatch, tmp_path, capsys
) -> None:
    """SPEC-W2-05 I1: a timed-out entry's cash is NOT released to the sweep.

    ``_submit_entry_limit`` returns ``False`` for both a clean refusal and a
    venue timeout, so the reservation used to be released on the timeout -- and
    the treasury sweep then spent dollars the possibly-live entry still needed.
    The ledger, the pass telemetry and the order-id set must all keep the clip.
    """
    _isolate_paths(monkeypatch, tmp_path)
    broker = _TimingOutBroker(
        held_qty=0.0, quote={"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0.0}
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    execution._hardened_buy(
        broker, "AAPL", 100.0, ctx, prob_up=0.99, model=FakeModel(0.99)
    )

    assert len(broker.intents) == 1  # the LIMIT entry really was attempted
    intent = broker.intents[0]
    assert intent.side == "buy" and intent.order_style == "limit"
    assert intent.limit_price is not None and intent.limit_price > 0.0

    # Nothing was acknowledged...
    assert ctx.telemetry.submitted == 0
    # ...but the cash commitment is still reserved, in BOTH places.
    notional = intent.quantity * 100.0
    assert ctx.telemetry.submitted_buy_notional == pytest.approx(notional)
    assert ctx.ledger.cur_notional[execution._norm_key("AAPL")] == pytest.approx(
        notional
    )


def test_an_ambiguous_gardener_topup_keeps_its_cash_commitment(
    monkeypatch, tmp_path, capsys
) -> None:
    """SPEC-W2-05 I1: the Gardener top-up path reserves on ambiguity too."""
    _isolate_paths(monkeypatch, tmp_path)
    broker = _TimingOutBroker(
        held_qty=1.0, quote={"bid": 99.99, "ask": 100.01, "quote_age_seconds": 0.0}
    )
    ctx = _pass_ctx(sentiment={"AAPL": {"score": 8.0}})

    added = execution._resize_buy(
        broker,
        "AAPL",
        100.0,
        ctx,
        5.0,
        mode="topup",
        is_fractionable=True,
        state={},
        now=datetime.now(timezone.utc),
        model=FakeModel(0.99),
    )

    assert added is True  # the top-up was attempted, not silently dropped
    assert ctx.telemetry.submitted == 0
    assert len(broker.intents) == 1
    assert ctx.telemetry.submitted_buy_notional == pytest.approx(
        broker.intents[0].quantity * 100.0
    )
    assert ctx.ledger.cur_notional[execution._norm_key("AAPL")] > 0.0
