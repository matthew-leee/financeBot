"""SPEC-W2-02 / FBOT-03(b): the 1-hour crypto spot market-order loop is retired.

Coverage:

* ``config.CRYPTO_SPOT_EXECUTION_ENABLED`` defaults to False and its env parser
  is STRICT (invariant I5: ``"yes"`` raises, never truthy-coerces).
* The legacy/hardened order paths refuse crypto ENTRIES while disabled, and the
  processing universe drops unheld crypto targets; equities are unaffected (I1).
* The startup posture banner is emitted exactly once, and re-enabling the flag is
  LOUD (``CRYPTO-LEGACY`` warning) (I2/I4).
* Crypto prices/features are still ingested into the point-in-time feature store
  because they are macro risk signals (I3).
* Adversarial spellings (``btc/usd``, ``BTCUSD``, ``ETH-USD``) and a crypto pair
  accidentally listed in ``EQUITY_SYMBOLS`` cannot bypass the symbol-based guard.
* Dual-engine ENTRIES are ALWAYS limit orders (SPEC-W2-04 I2, which superseded
  the crypto-only rule): crypto can never churn through market orders, and
  equities now get a quote-shaped limit with a finite price too.
"""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src import execution, tactical_executor
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.fifo import FIFOInventory
from src.guardrails import RiskState
from src.tactical_executor import TacticalSignal
# Reuse the existing hermetic harnesses instead of forking a second broker /
# executor double: the legacy order-path doubles live in the hardening suite and
# the dual-engine harness in the tactical-executor suite (both offline).
from tests.test_execution_hardening import (
    Broker,
    Model,
    _bars,
    _ctx,
    _snap,
)
from tests.test_tactical_executor import NOW as TACTICAL_NOW
from tests.test_tactical_executor import _TelemetryBroker, _alloc, _executor, _target

# Fixed decision timestamp for the feature-store snapshot assertions.
AS_OF = datetime(2026, 6, 1, 15, 30, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# I5 -- the flag itself
# ---------------------------------------------------------------------------


def test_crypto_flag_defaults_false() -> None:
    assert config.CRYPTO_SPOT_EXECUTION_ENABLED is False
    assert execution.crypto_spot_execution_enabled() is False


def test_crypto_flag_invalid_value_raises(monkeypatch) -> None:
    """I5: an unknown/ambiguous value is a config error, not a truthy guess."""
    monkeypatch.setenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", "yes")
    try:
        with pytest.raises(ValueError):
            importlib.reload(config)
    finally:
        monkeypatch.delenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raising=False)
        importlib.reload(config)
    assert config.CRYPTO_SPOT_EXECUTION_ENABLED is False


@pytest.mark.parametrize(
    "raw,expected",
    [("true", True), ("TRUE", True), ("1", True), ("false", False),
     ("0", False), ("", False)],
)
def test_crypto_flag_strict_values(monkeypatch, raw, expected) -> None:
    monkeypatch.setenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raw)
    try:
        cfg = importlib.reload(config)
        assert cfg.CRYPTO_SPOT_EXECUTION_ENABLED is expected
    finally:
        monkeypatch.delenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raising=False)
        importlib.reload(config)


# ---------------------------------------------------------------------------
# I2/I4 -- loud, exactly-once startup posture
# ---------------------------------------------------------------------------


def test_enabling_flag_logs_loud_warning(monkeypatch, capsys) -> None:
    monkeypatch.setenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", "true")
    try:
        cfg = importlib.reload(config)
        assert cfg.CRYPTO_SPOT_EXECUTION_ENABLED is True
        banner = cfg.log_crypto_execution_posture()
    finally:
        monkeypatch.delenv("FINANCEBOT_CRYPTO_SPOT_ENABLED", raising=False)
        importlib.reload(config)

    captured = capsys.readouterr().out
    assert "CRYPTO-LEGACY" in banner
    assert "CRYPTO-LEGACY" in captured
    assert "WARNING" in captured


def test_disabled_posture_is_logged(monkeypatch, capsys) -> None:
    importlib.reload(config)
    banner = config.log_crypto_execution_posture()
    config.log_crypto_execution_posture()  # idempotent: once per posture

    captured = capsys.readouterr().out
    assert banner == "[config] crypto spot execution DISABLED (FBOT-03b)"
    assert captured.count("[config] crypto spot execution DISABLED (FBOT-03b)") == 1


def test_run_logs_crypto_posture_once(monkeypatch, tmp_path, capsys) -> None:
    """``run()`` states the posture before any broker/model work (I2)."""
    # Fresh module state: the banner is emitted once per process, so a previous
    # test in this session must not consume it.
    importlib.reload(config)
    monkeypatch.setattr(config, "MODEL_PATH", str(tmp_path / "missing_model.json"))
    monkeypatch.setattr(
        config, "FEATURE_META_PATH", str(tmp_path / "missing_meta.json")
    )

    with pytest.raises(SystemExit):
        execution.run()

    out = capsys.readouterr().out
    assert out.count("[config] crypto spot execution DISABLED (FBOT-03b)") == 1


# ---------------------------------------------------------------------------
# I1 -- no crypto orders while disabled; equities unaffected
# ---------------------------------------------------------------------------


def test_legacy_loop_skips_crypto_when_disabled(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(config, "ORDER_ACK_LOG_PATH", str(tmp_path / "acks.csv"))
    monkeypatch.setattr(config, "TRADES_LOG_PATH", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())
    broker = Broker()

    # The universe the loop iterates never contains an UNHELD crypto target.
    processing = execution.build_processing_universe(
        ["AAPL", "BTC/USD"], _snap(), FIFOInventory()
    )
    assert processing == ["AAPL"]

    ctx = _ctx(
        sentiment={"AAPL": {"score": 8.0}, "BTC": {"score": 8.0}},
        active=("AAPL", "BTC/USD"),
    )
    for symbol in processing + ["BTC/USD"]:  # explicit crypto pass as belt & braces
        execution.process_symbol_hardened(symbol, Model(0.99), broker, ctx)

    assert [order[0] for order in broker.orders] == ["AAPL"]  # equities unaffected
    assert "BTC/USD" not in {order[0] for order in broker.orders}
    assert ctx.telemetry.skipped.get("crypto_spot_disabled") == 1


def test_legacy_process_symbol_refuses_crypto_entry(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())

    broker = Broker()
    execution.process_symbol(
        "BTC/USD", Model(0.99), broker, {"BTC": {"score": 8.0}}
    )

    assert broker.orders == []


def test_held_crypto_stays_in_universe_and_can_exit(monkeypatch) -> None:
    """Excluding HELD crypto would strand the position; exits must stay possible."""
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(execution, "fetch_bars", lambda symbol, lookback_days: _bars())

    from types import SimpleNamespace

    held = SimpleNamespace(
        symbol="BTC/USD", qty="0.01", market_value="500", avg_entry_price="50000"
    )
    snap = _snap(positions=[held])

    assert execution.build_processing_universe(
        ["AAPL"], snap, FIFOInventory()
    ) == ["AAPL", "BTC/USD"]

    broker = Broker()
    ctx = _ctx(
        snapshot=snap,
        sentiment={"BTC": {"score": 8.0}},
        active=("BTC/USD",),
    )
    execution.process_symbol_hardened("BTC/USD", Model(0.01), broker, ctx)

    assert broker.orders == [("BTC/USD", 0.01, "sell")]


def test_gardener_topup_of_crypto_is_refused(monkeypatch) -> None:
    """A top-up is an entry: the crypto posture applies to the Gardener too."""
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    broker = Broker()
    ctx = _ctx(sentiment={"BTC": {"score": 8.0}}, active=("BTC/USD",))

    added = execution._resize_buy(
        broker, "BTC/USD", 50_000.0, ctx, 5.0, mode="topup",
        is_fractionable=True, state={}, now=datetime.now(timezone.utc),
    )

    assert added is False
    assert broker.orders == []
    assert ctx.telemetry.skipped.get("crypto_spot_disabled") == 1


# ---------------------------------------------------------------------------
# Adversarial: symbol normalization is the only thing that decides
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "symbol",
    ["BTC/USD", "btc/usd", "Btc/Usd", "BTCUSD", "btcusd", "ETH-USD", "ETHUSD", "BTC"],
)
def test_crypto_spellings_are_detected(symbol) -> None:
    assert execution.is_crypto_asset(symbol) is True


@pytest.mark.parametrize(
    "symbol", ["AAPL", "MSFT", "SETH", "BITI", "PSQ", "SH", "SPY", "", None]
)
def test_non_crypto_symbols_are_not_detected(symbol) -> None:
    assert execution.is_crypto_asset(symbol) is False


@pytest.mark.parametrize("symbol", ["btc/usd", "BTCUSD", "ETHUSD"])
def test_aliased_crypto_target_is_still_blocked(monkeypatch, symbol) -> None:
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(execution, "fetch_bars", lambda s, lookback_days: _bars())
    broker = Broker()
    ctx = _ctx(sentiment={"BTC": {"score": 8.0}, "ETH": {"score": 8.0}}, active=(symbol,))

    execution.process_symbol_hardened(symbol, Model(0.99), broker, ctx)

    assert broker.orders == []
    assert ctx.telemetry.skipped.get("crypto_spot_disabled") == 1


def test_crypto_added_to_equity_symbols_is_still_blocked(monkeypatch) -> None:
    """The guard is symbol-based, never `EQUITY_SYMBOLS` membership-based."""
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)
    monkeypatch.setattr(config, "EQUITY_SYMBOLS", ["AAPL", "BTCUSD"])
    monkeypatch.setattr(config, "CRYPTO_SYMBOLS", ["BTC/USD"])
    monkeypatch.setattr(execution, "fetch_bars", lambda s, lookback_days: _bars())

    assert execution.is_crypto_asset("BTCUSD") is True
    assert execution.build_processing_universe(
        ["BTCUSD"], _snap(), FIFOInventory()
    ) == []

    broker = Broker()
    ctx = _ctx(sentiment={"BTC": {"score": 8.0}}, active=("BTCUSD",))
    execution.process_symbol_hardened("BTCUSD", Model(0.99), broker, ctx)
    assert broker.orders == []


# ---------------------------------------------------------------------------
# I3 -- crypto DATA ingestion is untouched (macro risk signals)
# ---------------------------------------------------------------------------


def _populate_crypto(store: PointInTimeFeatureStore, symbol: str) -> None:
    """Daily closes (interday) + hourly bars (intraday) for one crypto pair."""
    records: list[PointInTimeRecord] = []
    days = 300
    for day in range(days):
        event_time = AS_OF - timedelta(days=days - 1 - day)
        close = 100.0 + day * 0.1
        revision = event_time.date().isoformat()
        for field, value in (
            ("close", close),
            ("high", close * 1.01),
            ("low", close * 0.99),
            ("volume", 1000.0 + day),
        ):
            records.append(
                PointInTimeRecord(
                    event_time=event_time,
                    available_at=event_time,
                    source="test",
                    entity_id=symbol,
                    field=field,
                    value=value,
                    revision_id=revision,
                )
            )
    for hour in range(48):
        bar_start = AS_OF - timedelta(hours=48 - hour)
        close = 100.0 + hour * 0.05
        revision = f"{symbol}:{bar_start.isoformat()}"
        for field, value in (
            ("close", close),
            ("high", close * 1.002),
            ("low", close * 0.998),
            ("volume", 500.0 + hour),
        ):
            records.append(
                PointInTimeRecord(
                    event_time=bar_start,
                    available_at=bar_start + timedelta(hours=1),
                    source="alpaca",
                    entity_id=symbol,
                    field=field,
                    value=value,
                    revision_id=revision,
                )
            )
    store.upsert_records(records)


def test_dual_engine_still_ingests_crypto_features(monkeypatch, tmp_path) -> None:
    # The ORDER path is disabled; the DATA path must be entirely unaffected.
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", False)

    store = PointInTimeFeatureStore(str(tmp_path / "store"))
    _populate_crypto(store, "BTC/USD")
    store.save_to_disk()

    intraday = store.build_intraday_snapshot(
        symbols=["BTC/USD"],
        as_of=AS_OF,
        lookback_minutes=config.INTRADAY_LOOKBACK_MINUTES,
    )
    assert "BTC/USD" in intraday.frame.index
    intraday_row = intraday.frame.loc["BTC/USD"]
    assert np.isfinite(float(intraday_row["last_price"]))
    assert float(intraday_row["last_price"]) > 0
    assert np.isfinite(float(intraday_row["bar_range_bps"]))

    interday = store.build_interday_snapshot(
        universe=["BTC/USD"], as_of=AS_OF, news_tau=timedelta(days=7)
    )
    assert "BTC/USD" in interday.frame.index
    interday_row = interday.frame.loc["BTC/USD"]
    assert np.isfinite(float(interday_row["ret_20"]))
    assert np.isfinite(float(interday_row["vol_20"]))


# ---------------------------------------------------------------------------
# Dual engine: crypto entries must be LIMIT orders (never market churn)
# ---------------------------------------------------------------------------


def _crypto_executor(tmp_path, broker, symbol="BTC/USD", price=50_000.0):
    matrix = _alloc({symbol: _target(symbol, 0.1)})
    executor, pm, _ = _executor(tmp_path, broker, matrix, {symbol: price})
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    return executor, pm, decision, matrix


def test_tactical_crypto_entry_is_never_a_market_order(monkeypatch, tmp_path) -> None:
    """SPEC-W2-04 I2 supersedes the crypto-only rule: an entry is ALWAYS a limit.

    The signal carries no explicit limit price here, so the executor shapes one
    from the live quote -- the point is that a market-order entry is now
    impossible for every instrument, not just for crypto. SPEC-W7-01 item 3
    additionally gates NEW spot entries on the explicit opt-in flag, so this
    pre-existing coverage of the entry PATH must arm it.
    """
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", True, raising=False)
    broker = _TelemetryBroker()
    broker.equity = 1000.0
    broker.set_positions([])
    executor, pm, decision, matrix = _crypto_executor(tmp_path, broker)

    intent = executor.process_symbol(
        symbol="BTC/USD", allocation=matrix, risk_decision=decision, now=TACTICAL_NOW
    )

    assert intent is not None
    assert intent.order_style == "limit"
    assert intent.limit_price is not None and intent.limit_price > 0.0
    assert len(broker.submitted) == 1


def test_tactical_crypto_limit_entry_is_allowed(monkeypatch, tmp_path) -> None:
    # SPEC-W7-01 item 3: spot crypto entries require the explicit opt-in; this
    # test covers the limit-entry path when the operator has armed it.
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", True, raising=False)
    broker = _TelemetryBroker()
    broker.equity = 1000.0
    broker.set_positions([])
    executor, pm, decision, matrix = _crypto_executor(tmp_path, broker)

    # A signal limit price is IGNORED for entries (SPEC-W2-04 I2): the only
    # approved price is the one the net-edge breakdown shaped from the live
    # quote, so a signal can never post an entry the hurdle did not price.
    monkeypatch.setattr(
        tactical_executor,
        "compute_tactical_signal",
        lambda *, symbol, intraday_features: TacticalSignal(
            symbol=symbol,
            action="buy",
            urgency=1.0,
            confidence=1.0,
            limit_price=49_990.0,
            reason="passive crypto limit",
        ),
    )

    intent = executor.process_symbol(
        symbol="BTC/USD", allocation=matrix, risk_decision=decision, now=TACTICAL_NOW
    )

    assert intent is not None
    assert intent.order_style == "limit"
    breakdown = executor._last_edge_breakdown["BTC/USD"]
    assert breakdown.allowed is True
    assert intent.limit_price == pytest.approx(breakdown.limit_price_buy)
    assert intent.limit_price != pytest.approx(49_990.0)
    assert len(broker.submitted) == 1


def test_tactical_equity_entry_is_also_a_limit_order(tmp_path) -> None:
    """SPEC-W2-04 I2: EVERY entry carries a finite limit price (equities too)."""
    broker = _TelemetryBroker()
    broker.equity = 1000.0
    broker.set_positions([])
    executor, pm, decision, matrix = _crypto_executor(
        tmp_path, broker, symbol="AAA", price=100.0
    )

    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=TACTICAL_NOW
    )

    assert intent is not None
    assert intent.order_style == "limit"
    assert intent.limit_price is not None and intent.limit_price > 0.0
    assert len(broker.submitted) == 1
