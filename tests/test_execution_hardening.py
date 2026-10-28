from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import config
from src import execution
from src.broker import BrokerRiskSnapshot
from src.guardrails import RiskPolicy


class Model:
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
        return self.prob_up


class Broker:
    def __init__(self) -> None:
        self.orders: list[tuple[str, float, str]] = []
        self.intents: list = []
        self.cancel_all_called = 0

    def get_quote(self, symbol: str) -> dict:
        """Fresh symbol book: 100.0 mid with a 2 bps spread (SPEC-W2-04 I3)."""
        return {"bid": 99.99, "ask": 100.01, "timestamp": datetime.now(timezone.utc)}

    def submit_order_intent(self, intent, client_order_id: str) -> str:
        """SPEC-W2-04 I2: entries are LIMIT orders with a finite price."""
        assert intent.order_style == "limit"
        assert intent.limit_price is not None and intent.limit_price > 0
        self.intents.append(intent)
        self.orders.append((intent.symbol, intent.quantity, intent.side))
        return "fake-order-id"

    def submit_market_order(self, symbol: str, qty: float, side: str) -> bool:
        self.orders.append((symbol, qty, side))
        return True

    def cancel_all_open_orders(self) -> bool:
        self.cancel_all_called += 1
        return True


def _bars(rows: int = 40, start: float = 100.0) -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=rows, freq="h", tz="UTC")
    price = float(start)
    closes: list[float] = []
    for i in range(rows):
        # Alternating gains/losses keep RSI and rolling-volatility features finite.
        price += 0.8 if i % 3 else -0.6
        closes.append(price)
    close = pd.Series(closes, index=index, dtype="float64")
    return pd.DataFrame(
        {
            "open": close - 0.5,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": [1000 + (i % 7) * 25 for i in range(rows)],
        },
        index=index,
    )


def _pos(symbol="AAPL", qty=1.0, market_value=100.0):
    return SimpleNamespace(symbol=symbol, qty=str(qty), market_value=str(market_value), avg_entry_price="100")


def _order(symbol="AAPL", side="buy", qty=0.01, limit_price=100.0):
    return SimpleNamespace(symbol=symbol, side=side, qty=str(qty), limit_price=str(limit_price))


def _snap(*, equity=1000.0, positions=None, orders=None, equity_ok=True, positions_ok=True, open_orders_ok=True):
    return BrokerRiskSnapshot(
        equity=equity,
        positions=list(positions or []),
        open_orders=list(orders or []),
        equity_ok=equity_ok,
        positions_ok=positions_ok,
        open_orders_ok=open_orders_ok,
    )


def _policy(**kw):
    data = dict(
        profile="test",
        max_position_pct=None,
        max_gross_exposure_pct=None,
        daily_loss_pct=None,
        max_position_size_abs=5.0,
        daily_loss_limit_abs=10.0,
        max_open_positions=3,
    )
    data.update(kw)
    return RiskPolicy(**data)


def _ctx(
    *,
    snapshot=None,
    market_open=True,
    policy=None,
    active=("AAPL",),
    sentiment=None,
    macro_state=None,
):
    return execution._Pass(
        policy=policy or _policy(),
        snapshot=snapshot or _snap(),
        market_open=market_open,
        sentiment=sentiment or {"AAPL": {"score": 8.0}, "BTC": {"score": 8.0}},
        active_target_keys={execution._norm_key(s) for s in active},
        macro_state=macro_state,
    )


def _enable_macro_overlay(monkeypatch) -> None:
    """Enable the SPEC-W2-01 overlay so hedge mechanics are reachable."""
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)


def _risk_off_state(edge_bps: float = 60.0) -> dict:
    """Confirmed, FRESH RISK_OFF state with real quote evidence (SPEC-W2-01)."""
    return {
        "state": "RISK_OFF_CONFIRMED",
        "risk_off_confirmed": True,
        "as_of": datetime.now(timezone.utc),
        "stale": False,
        "expected_edge_bps": edge_bps,
        "bid": 99.99,
        "ask": 100.01,
        "quote_age_seconds": 0.0,
        "horizon_days": 1,
    }


# --- market-hours gating ---------------------------------------------------

def test_closed_equity_market_skips_equity_bars_and_orders(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: calls.append(symbol) or _bars())
    broker = Broker()

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx(market_open=False))

    assert calls == []
    assert broker.orders == []


def test_crypto_remains_eligible_while_equity_market_closed(monkeypatch) -> None:
    # SPEC-W2-02 re-arms the retired crypto spot path only via the explicit flag.
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", True)
    calls: list[str] = []
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: calls.append(symbol) or _bars())
    broker = Broker()

    execution.process_symbol_hardened("BTC/USD", Model(0.99), broker, _ctx(market_open=False, active=("BTC/USD",)))

    assert calls == ["BTC/USD"]
    assert len(broker.orders) == 1
    assert broker.orders[0][0] == "BTC/USD"


def test_crypto_entry_refused_while_equity_market_closed_and_spot_disabled(
    monkeypatch,
) -> None:
    """FBOT-03b: disabled crypto spot refuses the entry even around the clock."""
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    ctx = _ctx(market_open=False, active=("BTC/USD",))

    execution.process_symbol_hardened("BTC/USD", Model(0.99), broker, ctx)

    assert broker.orders == []
    assert ctx.telemetry.skipped.get("crypto_spot_disabled") == 1


def test_clock_failure_fails_closed_for_equities(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: calls.append(symbol) or _bars())
    broker = Broker()

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx(market_open=None))

    assert calls == []
    assert broker.orders == []


# --- broker truth and pre-trade risk gate ----------------------------------

def test_unknown_equity_allows_verified_reduction_but_blocks_buy(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    unknown_equity = _snap(equity=None, equity_ok=False, positions=[_pos("AAPL", qty=1.0, market_value=100.0)])

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx(snapshot=unknown_equity))
    assert broker.orders == []

    execution.process_symbol_hardened("AAPL", Model(0.01), broker, _ctx(snapshot=unknown_equity))
    assert broker.orders == [("AAPL", 1.0, "sell")]


@pytest.mark.parametrize("positions_ok,open_orders_ok", [(False, True), (True, False)])
def test_unknown_positions_or_open_orders_blocks_new_orders(monkeypatch, positions_ok, open_orders_ok) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    snap = _snap(positions_ok=positions_ok, open_orders_ok=open_orders_ok)

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx(snapshot=snap))

    assert broker.orders == []


def test_repeated_buys_cannot_exceed_total_symbol_cap(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars(start=100.0))
    broker = Broker()
    snap = _snap(orders=[_order("AAPL", "buy", qty=0.04, limit_price=100.0)])  # pending $4

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx(snapshot=snap))

    assert broker.orders == []


def test_pending_buys_count_toward_open_position_limit(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    policy = _policy(max_open_positions=1)
    snap = _snap(orders=[_order("MSFT", "buy", qty=0.01, limit_price=100.0)])

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx(snapshot=snap, policy=policy))

    assert broker.orders == []


def test_pending_buys_count_toward_gross_exposure_limit(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    policy = _policy(max_position_size_abs=100.0, max_gross_exposure_pct=0.10)
    snap = _snap(equity=100.0, orders=[_order("MSFT", "buy", qty=0.08, limit_price=100.0)])  # pending $8

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx(snapshot=snap, policy=policy))

    assert broker.orders == []


def test_oversized_sell_cannot_open_short(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    snap = _snap(positions=[_pos("AAPL", qty=0.25, market_value=25.0)])

    execution.process_symbol_hardened("AAPL", Model(0.01), broker, _ctx(snapshot=snap))

    assert broker.orders == [("AAPL", 0.25, "sell")]


def test_gross_exposure_blocks_increase_while_exit_allowed(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    policy = _policy(max_position_size_abs=100.0, max_gross_exposure_pct=0.10)
    over_gross = _snap(equity=100.0, positions=[_pos("MSFT", qty=1.0, market_value=15.0)])

    buy_broker = Broker()
    execution.process_symbol_hardened("AAPL", Model(0.99), buy_broker, _ctx(snapshot=over_gross, policy=policy))
    assert buy_broker.orders == []

    sell_broker = Broker()
    execution.process_symbol_hardened("MSFT", Model(0.01), sell_broker, _ctx(snapshot=over_gross, policy=policy, active=("AAPL",)))
    assert sell_broker.orders == [("MSFT", 1.0, "sell")]


def test_non_target_held_symbol_cannot_increase_but_can_sell(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    snap = _snap(positions=[_pos("MSFT", qty=1.0, market_value=100.0)])

    buy_broker = Broker()
    execution.process_symbol_hardened("MSFT", Model(0.99), buy_broker, _ctx(snapshot=snap, active=("AAPL",)))
    assert buy_broker.orders == []

    sell_broker = Broker()
    execution.process_symbol_hardened("MSFT", Model(0.01), sell_broker, _ctx(snapshot=snap, active=("AAPL",)))
    assert sell_broker.orders == [("MSFT", 1.0, "sell")]


# --- hedges, cache, and breaker -------------------------------------------

def test_hedge_opens_only_through_existing_selection_and_risk_gate(monkeypatch) -> None:
    def fake_select(symbol, bar_fetcher, exclude=None):
        return "PSQ"

    _enable_macro_overlay(monkeypatch)
    monkeypatch.setattr(execution, "select_hedge_asset", fake_select)
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()

    execution.process_symbol_hardened(
        "AAPL",
        Model(0.99),
        broker,
        _ctx(
            sentiment={"AAPL": {"score": 1.0}},
            macro_state=_risk_off_state(),
        ),
    )

    assert broker.orders and broker.orders[0][0] == "PSQ"


def test_hedge_never_opens_on_weak_sentiment_alone(monkeypatch) -> None:
    """SPEC-W2-01: no overlay flag => weak sentiment buys nothing at all."""

    def fake_select(symbol, bar_fetcher, exclude=None):
        return "PSQ"

    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    monkeypatch.setattr(execution, "select_hedge_asset", fake_select)
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    ctx = _ctx(
        sentiment={"AAPL": {"score": 1.0}},
        macro_state=_risk_off_state(),
    )

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert broker.orders == []
    assert ctx.telemetry.skipped.get("declined_weak_sentiment") == 1


def test_each_symbol_bars_fetched_at_most_once_per_pass(monkeypatch) -> None:
    calls: dict[str, int] = {}

    def fake_fetch(symbol, lookback_days):
        calls[symbol] = calls.get(symbol, 0) + 1
        return _bars(start=100.0 if symbol != "PSQ" else 50.0)

    def fake_select(symbol, bar_fetcher, exclude=None):
        # Simulates existing hedge-selection calls; the selected hedge is reused
        # by _hardened_pivot instead of fetched again.
        bar_fetcher(symbol, lookback_days=30)
        bar_fetcher("PSQ", lookback_days=30)
        return "PSQ"

    _enable_macro_overlay(monkeypatch)
    monkeypatch.setattr(execution, "fetch_bars", fake_fetch)
    monkeypatch.setattr(execution, "select_hedge_asset", fake_select)
    broker = Broker()

    execution.process_symbol_hardened(
        "AAPL",
        Model(0.99),
        broker,
        _ctx(
            sentiment={"AAPL": {"score": 1.0}},
            macro_state=_risk_off_state(),
        ),
    )

    assert calls["AAPL"] == 1
    assert calls["PSQ"] == 1


def test_circuit_breaker_shutdown_cancels_open_orders(tmp_path, monkeypatch) -> None:
    import config
    from src import guardrails

    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    guardrails.record_equity_anchor(100.0)
    broker = Broker()
    policy = _policy(daily_loss_limit_abs=10.0)
    snap = _snap(equity=89.0)

    with pytest.raises(SystemExit) as exc:
        execution._enforce_circuit_breaker(broker, policy, snap)

    assert exc.value.code == 1
    assert broker.cancel_all_called == 1


def test_submitted_ack_does_not_mutate_fifo_or_realized_pnl(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "ORDER_ACK_LOG_PATH", str(tmp_path / "order_acks_log.csv"))
    monkeypatch.setattr(config, "TRADES_LOG_PATH", str(tmp_path / "trades_log.csv"))
    monkeypatch.setattr(config, "INVENTORY_STATE_PATH", str(tmp_path / "inventory.json"))
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())

    broker = Broker()
    execution.process_symbol_hardened("AAPL", Model(0.99), broker, _ctx())

    assert len(broker.orders) == 1
    ack_rows = pd.read_csv(tmp_path / "order_acks_log.csv")
    assert ack_rows.iloc[0]["ticker"] == "AAPL"
    assert not (tmp_path / "trades_log.csv").exists()
    assert not (tmp_path / "inventory.json").exists()


def test_pending_broker_sell_reserves_held_quantity(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()
    snap = _snap(
        positions=[_pos("AAPL", qty=1.0, market_value=100.0)],
        orders=[_order("AAPL", "sell", qty=0.6, limit_price=100.0)],
    )

    execution.process_symbol_hardened("AAPL", Model(0.01), broker, _ctx(snapshot=snap))

    assert broker.orders == [("AAPL", 0.4, "sell")]


def test_same_pass_pending_sell_cannot_duplicate_short(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    ctx = _ctx(snapshot=_snap(positions=[_pos("AAPL", qty=1.0, market_value=100.0)]))
    ctx.ledger.reserve_buy("AAPL", 100.0)

    first = Broker()
    execution._hardened_sell(first, "AAPL", 100.0, ctx)
    second = Broker()
    execution._hardened_sell(second, "AAPL", 100.0, ctx)

    assert first.orders == [("AAPL", 1.0, "sell")]
    assert second.orders == []


def test_unfilled_sell_ack_does_not_release_gross_headroom(monkeypatch) -> None:
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    policy = _policy(max_position_size_abs=100.0, max_gross_exposure_pct=0.10)
    snap = _snap(equity=100.0, positions=[_pos("AAPL", qty=1.0, market_value=10.0)])
    ctx = _ctx(snapshot=snap, policy=policy)
    ctx.ledger.reserve_buy("AAPL", 10.0)

    broker = Broker()
    execution._hardened_sell(broker, "AAPL", 10.0, ctx)
    assert broker.orders == [("AAPL", 1.0, "sell")]

    after = Broker()
    execution.process_symbol_hardened("MSFT", Model(0.99), after,
                                      _ctx(snapshot=snap, policy=policy, active=("MSFT",)))
    assert after.orders == []


# ---------------------------------------------------------------------------
# SPEC-W1-10 reviewer finding 1/5: the rolling 24h window is a precondition
# ---------------------------------------------------------------------------

def test_incomplete_window_pass_denies_buys_and_allows_exits(
    tmp_path, monkeypatch, capsys
) -> None:
    """A window shorter than 24h freezes new exposure -- it never blocks exits.

    A freshly created anchor used to make the breach check compare equity with
    itself (PnL = 0) and let the very same pass place new buys. The breaker now
    reports the partial window, the pass is marked degraded, and only
    exposure-increasing orders are refused.
    """
    from src import guardrails

    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    policy = _policy(daily_loss_limit_abs=10.0)
    snap = _snap(equity=1000.0, positions=[_pos("AAPL", qty=1.0, market_value=100.0)])
    ctx = _ctx(snapshot=snap, policy=policy)

    reason = execution._enforce_circuit_breaker(Broker(), policy, snap, ctx)

    assert reason is not None and "window_incomplete=true" in reason
    assert ctx.rolling_window_complete is False
    assert ctx.rolling_pnl_unknown is True  # no anchor existed before this pass
    assert (
        "[risk] rolling 24h window incomplete (window_incomplete=true); "
        "denying new entries"
    ) in capsys.readouterr().out

    # The window is genuinely persisted now, but it is still partial: an anchor
    # (and thus a sample) exists, so the PnL is known while the window is not.
    anchor, complete = guardrails.load_equity_window()
    assert anchor == pytest.approx(1000.0)
    assert complete is False

    ctx.mark_degraded(reason)
    buy_broker = Broker()
    execution.process_symbol_hardened("AAPL", Model(0.99), buy_broker, ctx)
    assert buy_broker.orders == []
    assert ctx.telemetry.skipped.get("degraded_breaker_pass") == 1

    # Reducing exposure must still work: a degraded pass may not trap capital.
    sell_ctx = _ctx(snapshot=snap, policy=policy)
    sell_ctx.mark_degraded(reason)
    sell_broker = Broker()
    execution.process_symbol_hardened("AAPL", Model(0.01), sell_broker, sell_ctx)
    assert sell_broker.orders == [("AAPL", 1.0, "sell")]


def test_complete_window_pass_is_not_degraded(tmp_path, monkeypatch) -> None:
    """Guard against over-blocking: 25h of persisted history keeps trading."""
    import json
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    now = datetime.now(timezone.utc)
    (tmp_path / "bot_state.json").write_text(
        json.dumps(
            {
                "equity_samples": [
                    {"ts": (now - timedelta(hours=25)).isoformat(), "equity": 1000.0}
                ]
            }
        ),
        encoding="utf-8",
    )
    policy = _policy(daily_loss_limit_abs=10.0)
    snap = _snap(equity=1000.0)
    ctx = _ctx(snapshot=snap, policy=policy)

    assert execution._enforce_circuit_breaker(Broker(), policy, snap, ctx) is None
    assert ctx.rolling_window_complete is True
    assert ctx.rolling_pnl_unknown is False

    broker = Broker()
    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)
    assert len(broker.orders) == 1 and broker.orders[0][2] == "buy"


def test_watchdog_heartbeat_records_broker_truth_and_market_data(
    tmp_path, monkeypatch
) -> None:
    """SPEC-W1-13: the legacy loop leaves per-pass heartbeats in bot_state.json."""
    import json
    from datetime import datetime, timezone

    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    stamp = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    snap = _snap(equity=1000.0)
    execution._build_pass_context(
        policy=_policy(),
        snapshot=snap,
        market_open=True,
        sentiment={},
        active_target_keys={"AAPL"},
        now=stamp,
    )
    state = json.loads((tmp_path / "bot_state.json").read_text(encoding="utf-8"))
    assert state["last_broker_truth_at"] == stamp.isoformat()

    class _LegacyBroker(Broker):
        def get_position_qty(self, ticker: str) -> float:
            return 0.0

        def get_open_positions(self) -> list:
            return []

    # ``process_symbol`` (the legacy per-symbol path) stamps the data heartbeat.
    execution.process_symbol("AAPL", Model(0.99), _LegacyBroker(), {})
    state = json.loads((tmp_path / "bot_state.json").read_text(encoding="utf-8"))
    assert "last_market_data_at" in state
    assert datetime.fromisoformat(state["last_market_data_at"]).tzinfo is not None

    # An untrusted snapshot is never a broker-truth heartbeat.
    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "no_truth.json"))
    execution._build_pass_context(
        policy=_policy(),
        snapshot=_snap(equity=None, equity_ok=False),
        market_open=True,
        sentiment={},
        active_target_keys={"AAPL"},
        now=stamp,
    )
    assert not (tmp_path / "no_truth.json").exists()
