"""Hedge-overlay guards: closed-market deferral + non-fractionable sizing.

SPEC-W2-01 retired the unconditional Active Pivot: weak sentiment is a veto.
The hedge mechanics below (correlation selection, closed-market deferral,
tier-aware fractionability) still exist, but only under the explicit macro
overlay (``MACRO_HEDGE_OVERLAY_ENABLED`` + confirmed RISK_OFF + net edge). These
tests therefore ENABLE the overlay and supply a confirmed macro state; the
default-path decline behavior is covered in ``tests/test_execution_hybrid.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import config
from src import execution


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
    """Offline double with fractionability control and a fresh symbol book."""

    def __init__(
        self, *, fractionable: bool | None = True, quote_price: float = 100.0
    ) -> None:
        self.orders: list[tuple[str, float, str]] = []
        self.intents: list = []
        self._fractionable = fractionable
        self._quote_price = float(quote_price)

    def is_fractionable(self, symbol: str):
        return self._fractionable

    def get_quote(self, symbol: str) -> dict:
        """Fresh 2 bps book around ``quote_price`` (SPEC-W2-04 I3)."""
        mid = self._quote_price
        return {
            "bid": round(mid * 0.9999, 6),
            "ask": round(mid * 1.0001, 6),
            "timestamp": datetime.now(timezone.utc),
        }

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


def _bars(rows: int, start: float, drift: float, *, freq: str = "1D") -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=rows, freq=freq, tz="UTC")
    closes = [start]
    for i in range(1, rows):
        closes.append(closes[-1] * (1.0 + drift + 0.001 * ((-1) ** i)))
    # Index MUST match the frame's index or DataFrame construction
    # label-aligns these columns into all-NaN.
    close = pd.Series(closes, index=index, dtype="float64", name="close")
    return pd.DataFrame(
        {
            "open": close - 0.5,
            # Price-PROPORTIONAL wicks: ATR-scaled slippage must stay in a
            # realistic band instead of paying $1 wicks on a $2.50 asset.
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": [1000.0 + (i % 7) * 25 for i in range(rows)],
        },
        index=index,
    )


def _correlation_universe(target: str = "BTC/USD") -> dict[str, pd.DataFrame]:
    """RWM is the unique strongest negative hedge (it is in INVERSE_SAFE_LIST)."""
    rng = np.random.default_rng(5)
    r = rng.normal(0.0, 0.01, 60)
    return {
        target: _bars_from_returns(r, start=100.0),
        "RWM": _neg_bars(r),
        # Decoys: uncorrelated / positively correlated.
        "PSQ": _bars(60, 25.0, 0.0),
        "DOG": _pos_bars(r),
    }


def _neg_bars(r: np.ndarray) -> pd.DataFrame:
    return _bars_from_returns(-r, start=50.0)


def _pos_bars(r: np.ndarray) -> pd.DataFrame:
    return _bars_from_returns(r.copy(), start=20.0)


def _bars_from_returns(returns: np.ndarray, *, start: float, freq: str = "1D") -> pd.DataFrame:
    index = pd.date_range("2026-01-01", periods=len(returns), freq=freq, tz="UTC")
    close = pd.Series(start * np.cumprod(1.0 + returns), index=index, dtype="float64")
    return pd.DataFrame(
        {
            "open": close - 0.5,
            # Price-PROPORTIONAL wicks: ATR-scaled slippage must stay in a
            # realistic band instead of paying $1 wicks on a $2.50 asset.
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": [1000.0 + (i % 7) * 25 for i in range(len(close))],
        },
        index=index,
    )


def _ctx(
    market_open: bool,
    sentiment: dict,
    active: tuple[str, ...],
    macro_state: dict | None = None,
) -> execution._Pass:
    return execution._Pass(
        policy=_policy(),
        snapshot=_snap(),
        market_open=market_open,
        sentiment=sentiment,
        active_target_keys={execution._norm_key(s) for s in active},
        macro_state=macro_state,
    )


def _enable_overlay(monkeypatch) -> None:
    """Opt into the macro-breakdown overlay (disabled by default, SPEC-W2-01)."""
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)


def _enable_crypto_spot(monkeypatch) -> None:
    """Re-arm the retired crypto spot path (FBOT-03b) for mechanics coverage.

    These tests use BTC/USD + ETH/USD targets to exercise hedge MECHANICS
    (correlation selection, closed-market deferral, fractionability). With the
    default-off crypto posture the hardened loop refuses crypto entries before
    any hedge logic, so the mechanics can only be reached with the flag on.
    """
    monkeypatch.setattr(config, "CRYPTO_SPOT_EXECUTION_ENABLED", True)


def _risk_off(edge_bps: float = 60.0) -> dict:
    """Confirmed, FRESH RISK_OFF state with a real quote and a passing edge.

    60 bps expected vs the 11 bps all-in cost of a 2 bps quote => net +49 bps.
    The overlay now requires a fresh ``as_of`` (``stale`` false) and real
    bid/ask evidence, so a fixture without them would (correctly) hold.
    """
    return {
        "state": "RISK_OFF_CONFIRMED",
        "risk_off_confirmed": True,
        "as_of": datetime.now(timezone.utc),
        "stale": False,
        "expected_edge_bps": edge_bps,
        "bid": 99.99,
        "ask": 100.01,
        "quote_age_seconds": 0.0,
        "atr_bps": 0.0,
        "horizon_days": 1,
    }


def _snap():
    from src.broker import BrokerRiskSnapshot

    return BrokerRiskSnapshot(
        equity=1000.0,
        positions=[],
        open_orders=[],
        equity_ok=True,
        positions_ok=True,
        open_orders_ok=True,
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
    from src.guardrails import RiskPolicy

    return RiskPolicy(**data)


# --- closed-market hedge deferral (overlay-gated) ---------------------------


def test_pivot_to_equity_hedge_deferred_when_market_closed(monkeypatch) -> None:
    _enable_overlay(monkeypatch)
    _enable_crypto_spot(monkeypatch)
    universe = _correlation_universe("BTC/USD")
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    ctx = _ctx(
        market_open=False,
        sentiment={"BTC": {"score": 1.0}},
        active=("BTC/USD",),
        macro_state=_risk_off(),
    )

    execution.process_symbol_hardened("BTC/USD", Model(0.99), broker, ctx)

    assert broker.orders == []  # deferred, not queued at a stale price
    assert ctx.telemetry.skipped.get("hedge_market_closed") == 1
    assert ctx.telemetry.skipped.get("declined_weak_sentiment") == 1


def test_pivot_proceeds_when_hedge_market_open(monkeypatch) -> None:
    _enable_overlay(monkeypatch)
    _enable_crypto_spot(monkeypatch)
    universe = _correlation_universe("BTC/USD")
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker(quote_price=50.0)  # RWM trades near $50 in this fixture
    ctx = _ctx(
        market_open=True,
        sentiment={"BTC": {"score": 1.0}},
        active=("BTC/USD",),
        macro_state=_risk_off(),
    )

    execution.process_symbol_hardened("BTC/USD", Model(0.99), broker, ctx)

    assert len(broker.orders) == 1
    symbol, qty, side = broker.orders[0]
    assert symbol == "RWM" and side == "buy"
    assert qty > 0
    # I2: the hedge went out as a LIMIT order priced by the breakdown, never as
    # a market order, and the price is on the hedge's own book (NOT the target's).
    assert broker.intents[0].order_style == "limit"
    assert 40.0 < broker.intents[0].limit_price < 60.0


def test_hardened_pivot_not_called_without_confirmed_macro(monkeypatch) -> None:
    """The hedge selector must not even be reached on an unconfirmed breakdown."""
    calls: list[tuple] = []

    def _spy(*args, **kwargs):
        calls.append(args)
        return execution.HedgeOverlayDecision(False, "spy")

    _enable_overlay(monkeypatch)
    monkeypatch.setattr(execution, "_hardened_pivot", _spy)
    universe = _correlation_universe("AAPL")
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    ctx = _ctx(
        market_open=True,
        sentiment={"AAPL": {"score": 1.0}},
        active=("AAPL",),
        # A stress REGIME without risk-off confirmation is not a hedge mandate.
        macro_state={"state": "CREDIT_STRESS", "risk_off_confirmed": False},
    )

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert calls == []
    assert broker.orders == []
    assert ctx.telemetry.skipped.get("macro_not_risk_off") == 1
    assert ctx.telemetry.skipped.get("declined_weak_sentiment") == 1


def test_hardened_pivot_reached_once_preconditions_pass(monkeypatch) -> None:
    """Positive control: confirmed risk-off + edge DOES reach the hedge selector."""
    calls: list[tuple] = []

    def _spy(*args, **kwargs):
        calls.append(args)
        return execution.HedgeOverlayDecision(True, "ok", hedge="PSQ", submitted=True)

    _enable_overlay(monkeypatch)
    monkeypatch.setattr(execution, "_hardened_pivot", _spy)
    universe = _correlation_universe("AAPL")
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    ctx = _ctx(
        market_open=True,
        sentiment={"AAPL": {"score": 1.0}},
        active=("AAPL",),
        macro_state=_risk_off(),
    )

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert len(calls) == 1
    assert ctx.telemetry.skipped.get("declined_weak_sentiment") is None


def test_weak_sentiment_without_overlay_places_no_hedge(monkeypatch, capsys) -> None:
    """Default path: weak sentiment is a VETO even with a hedge universe ready."""
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", False)
    universe = _correlation_universe("AAPL")
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    ctx = _ctx(
        market_open=True,
        sentiment={"AAPL": {"score": 1.0}},
        active=("AAPL",),
        macro_state=_risk_off(),  # ignored unless the flag is on
    )

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert broker.orders == []
    assert ctx.telemetry.skipped.get("declined_weak_sentiment") == 1
    assert "declined_weak_sentiment" in capsys.readouterr().out


# --- non-fractionable whole-share sizing -------------------------------------


def test_non_fractionable_uses_whole_shares(monkeypatch) -> None:
    universe = {"AAPL": _bars(40, start=2.5, drift=0.0)}
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    # The broker book must agree with the $2.50 bars (within the 2 bps spread),
    # otherwise sizing against max(reference, limit) uses a $100 quote and the
    # notional cap leaves no affordable whole share.
    broker = Broker(fractionable=False, quote_price=2.5)
    quote = broker.get_quote("AAPL")
    assert quote["bid"] == pytest.approx(2.4997, abs=1e-4)
    assert quote["ask"] == pytest.approx(2.5003, abs=1e-4)
    ctx = _ctx(market_open=True, sentiment={"AAPL": {"score": 8.0}}, active=("AAPL",))

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert len(broker.orders) == 1
    _, qty, side = broker.orders[0]
    assert side == "buy"
    assert float(qty) == 2.0  # floor($5 cap / $2.5) = 2 whole shares


def test_non_fractionable_below_one_share_skips(monkeypatch) -> None:
    universe = {"SETH": _bars(40, start=33.15, drift=0.0)}
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker(fractionable=False)
    ctx = _ctx(market_open=True, sentiment={"SETH": {"score": 8.0}}, active=("SETH",))

    execution.process_symbol_hardened("SETH", Model(0.99), broker, ctx)

    assert broker.orders == []
    assert ctx.telemetry.skipped.get("non_fractionable_too_expensive") == 1


def test_fractionable_unknown_falls_back_to_legacy_sizing(monkeypatch) -> None:
    universe = {"AAPL": _bars(40, start=100.0, drift=0.0)}
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    broker.is_fractionable = None  # simulate "unknown": getattr -> not callable
    ctx = _ctx(market_open=True, sentiment={"AAPL": {"score": 8.0}}, active=("AAPL",))

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert len(broker.orders) == 1
    _, qty, _ = broker.orders[0]
    last_close = float(universe["AAPL"]["close"].iloc[-1])
    assert float(qty) * last_close <= config.MAX_POSITION_SIZE + 1e-6


# --- hedge pair lifecycle: unwind / rotation --------------------------------


def _pos(symbol="BITI", qty=0.25, market_value=5.0):
    return SimpleNamespace(
        symbol=symbol,
        qty=str(qty),
        market_value=str(market_value),
        avg_entry_price="19.3",
    )


def _snap_with_positions(positions) -> SimpleNamespace:
    from src.broker import BrokerRiskSnapshot

    return BrokerRiskSnapshot(
        equity=1000.0,
        positions=list(positions),
        open_orders=[],
        equity_ok=True,
        positions_ok=True,
        open_orders_ok=True,
    )


def test_legacy_pivot_helper_never_invoked(monkeypatch) -> None:
    """Behavioural twin of the AST guard: the wrapper is dead code on the path."""

    def _fail(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("_pivot_to_hedge must not be called")

    monkeypatch.setattr(execution, "_pivot_to_hedge", _fail)
    universe = _correlation_universe("AAPL")
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))

    class _FakeBroker:
        orders: list[tuple] = []

        def get_position_qty(self, symbol):
            return 0.0

        def get_open_positions(self):
            return []

        def submit_market_order(self, symbol, qty, side):  # pragma: no cover
            self.orders.append((symbol, qty, side))
            return True

    class _FakeModel:
        prob_up = 0.99

        def predict_up_proba(self, features_row):
            return self.prob_up

    broker = _FakeBroker()
    execution.process_symbol("AAPL", _FakeModel(), broker, {"AAPL": {"score": 1.0}})

    assert broker.orders == []


def test_pair_state_round_trip_and_corrupt_tolerance(tmp_path) -> None:
    path = str(tmp_path / "pairs.json")
    execution._save_hedge_pairs({"RWM": "BTC/USD"}, {"AAPL": "2026-08-27"}, {"BTC/USD"}, path)
    pairs, stamps, origins = execution._load_hedge_pairs(path)
    assert pairs == {"RWM": "BTC/USD"}
    assert stamps == {"AAPL": "2026-08-27"}
    assert origins == {"BTC/USD"}

    (tmp_path / "pairs.json").write_text("{broken", encoding="utf-8")
    pairs, stamps, origins = execution._load_hedge_pairs(str(tmp_path / "pairs.json"))
    assert pairs == {} and stamps == {} and origins == set()


def test_pivot_success_records_pair(tmp_path, monkeypatch, mock_broker=None) -> None:
    _enable_overlay(monkeypatch)
    _enable_crypto_spot(monkeypatch)
    universe = _correlation_universe("BTC/USD")
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker(quote_price=50.0)  # RWM trades near $50 in this fixture
    ctx = _ctx(
        market_open=True,
        sentiment={"BTC": {"score": 1.0}},
        active=("BTC/USD",),
        macro_state=_risk_off(),
    )
    path = str(tmp_path / "hedge_pairs.json")
    monkeypatch.setattr(config, "HEDGE_PAIRS_PATH", path)

    execution.process_symbol_hardened("BTC/USD", Model(0.99), broker, ctx)

    pairs, _, _ = execution._load_hedge_pairs(path)
    assert pairs.get("RWM") == "BTC/USD"


def test_unwind_fires_when_target_is_clean_buy(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "hedge_pairs.json")
    execution._save_hedge_pairs({"RWM": "BTC/USD"}, {}, {"BTC/USD"}, path)
    monkeypatch.setattr(config, "HEDGE_PAIRS_PATH", path)

    # Universe includes the held hedge AND its paired target (for readiness).
    universe = dict(_correlation_universe("BTC/USD"))
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))

    class HeldBroker(Broker):
        def __init__(self):
            super().__init__()

    broker = Broker()
    positions = [_pos("RWM")]
    snap = _snap_with_positions(positions)
    ctx = execution._Pass(
        policy=_policy(),
        snapshot=snap,
        market_open=True,
        sentiment={"BTC": {"score": 8.0}},  # explicit strong -> clean buy
        active_target_keys={execution._norm_key("BTC/USD")},
    )
    # Seed the in-memory ledger with the held hedge (mirrors real loop state).
    ctx.ledger.reserve_buy("RWM", 5.0)

    execution.process_symbol_hardened("RWM", Model(0.99), broker, ctx)

    assert len(broker.orders) == 1
    sym, qty, side = broker.orders[0]
    assert sym == "RWM" and side == "sell"
    pairs, _, _ = execution._load_hedge_pairs(path)
    assert "RWM" not in pairs  # consumed


def test_unwind_holds_when_sentiment_for_target_is_bad(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "hedge_pairs.json")
    execution._save_hedge_pairs({"RWM": "BTC/USD"}, {}, {"BTC/USD"}, path)
    monkeypatch.setattr(config, "HEDGE_PAIRS_PATH", path)

    universe = dict(_correlation_universe("BTC/USD"))
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    snap = _snap_with_positions([_pos("RWM")])
    ctx = execution._Pass(
        policy=_policy(),
        snapshot=snap,
        market_open=True,
        sentiment={"BTC": {"score": 2.0}},  # explicitly bad -> keep hedging
        active_target_keys={execution._norm_key("BTC/USD")},
    )
    ctx.ledger.reserve_buy("RWM", 5.0)

    execution.process_symbol_hardened("RWM", Model(0.99), broker, ctx)

    assert broker.orders == []
    pairs, _, _ = execution._load_hedge_pairs(path)
    assert pairs == {"RWM": "BTC/USD"}  # retained


def test_rotation_releases_direct_leg_on_bad_news(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "hedge_pairs.json")
    # Historical pivot origin recorded for AAPL.
    execution._save_hedge_pairs({}, {}, {"AAPL"}, path)
    monkeypatch.setattr(config, "HEDGE_PAIRS_PATH", path)

    universe = {"AAPL": _bars(60, 300.0, 0.0)}
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    snap = _snap_with_positions([_pos("AAPL", qty=1.0, market_value=100.0)])
    ctx = execution._Pass(
        policy=_policy(max_position_size_abs=5000.0),
        snapshot=snap,
        market_open=True,
        sentiment={"AAPL": {"score": 2.0}},  # explicitly bad news
        active_target_keys={execution._norm_key("AAPL")},
    )

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert len(broker.orders) == 1
    sym, qty, side = broker.orders[0]
    assert sym == "AAPL" and side == "sell"
    _, stamps, _ = execution._load_hedge_pairs(path)
    today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date().isoformat()
    assert stamps["AAPL"] == today


def test_rotation_damped_once_per_day(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "hedge_pairs.json")
    today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date().isoformat()
    execution._save_hedge_pairs({}, {"AAPL": today}, {"AAPL"}, path)
    monkeypatch.setattr(config, "HEDGE_PAIRS_PATH", path)

    universe = {"AAPL": _bars(60, 300.0, 0.0)}
    monkeypatch.setattr(execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame()))
    broker = Broker()
    snap = _snap_with_positions([_pos("AAPL")])
    ctx = execution._Pass(
        policy=_policy(),
        snapshot=snap,
        market_open=True,
        sentiment={"AAPL": {"score": 2.0}},
        active_target_keys={execution._norm_key("AAPL")},
    )

    execution.process_symbol_hardened("AAPL", Model(0.99), broker, ctx)

    assert broker.orders == []  # damped: already transitioned today


# --- fractionability-aware hedge selection -----------------------------------


def test_pivot_skips_non_fractionable_and_picks_runner_up(monkeypatch) -> None:
    _enable_overlay(monkeypatch)
    _enable_crypto_spot(monkeypatch)
    # SETH wins the raw correlation contest but is non-fractionable and one
    # share ($33) exceeds the $5 cap -> selection must fall to the runner-up.
    universe = _correlation_universe("ETH/USD")
    # SETH: strongest negative (perfect -r) but non-fractionable at $33/share.
    universe["SETH"] = _bars_from_returns(-_rng_returns(universe), start=33.0)
    monkeypatch.setattr(
        execution, "fetch_bars", lambda sym, lookback_days: universe.get(sym, pd.DataFrame())
    )

    class FracBroker(Broker):
        def is_fractionable(self, symbol):
            return symbol != "SETH"  # only SETH is non-fractionable

    broker = FracBroker(quote_price=50.0)  # RWM (the runner-up) trades near $50
    ctx = _ctx(
        market_open=True,
        sentiment={"ETH": {"score": 1.0}},
        active=("ETH/USD",),
        macro_state=_risk_off(),
    )

    execution.process_symbol_hardened("ETH/USD", Model(0.99), broker, ctx)

    assert len(broker.orders) == 1
    sym, _, side = broker.orders[0]
    assert sym == "RWM" and side == "buy"  # runner-up (corr -1.0) selected


def _rng_returns(universe):
    import numpy as np

    return np.random.default_rng(11).normal(0.0, 0.01, 60)
