"""SPEC-W2-01 / FBOT-03(a): sentiment is a VETO, the Active Pivot is retired.

The legacy ``process_symbol`` path must place NO order when the daily sentiment
score is explicitly weak. Inverse ETFs are reachable only through the explicit
macro-breakdown overlay (``MACRO_HEDGE_OVERLAY_ENABLED`` + confirmed RISK_OFF +
correlation bound + all-in net-edge hurdle), which is disabled by default.
"""

from __future__ import annotations

import ast
import importlib
import os
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src import execution
from src.trade_log import ORDER_ACK_LOG_COLUMNS


class FakeModel:
    def __init__(self, prob_up: float) -> None:
        self.prob_up = prob_up

    def predict_up_proba(self, features_row: pd.DataFrame) -> float:
        assert len(features_row) == 1
        return self.prob_up


class FakeBroker:
    def __init__(self, held_qty: float = 0.0) -> None:
        self.held_qty = held_qty
        self.orders: list[tuple[str, float, str]] = []

    def get_position_qty(self, symbol: str) -> float:
        return self.held_qty

    def get_open_positions(self) -> list:
        return []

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


def test_macro_overlay_accepts_explicit_net_edge(monkeypatch, tmp_path) -> None:
    """A supplied ``net_edge_bps`` counts only WITH the fresh quote proving it."""
    _isolate_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "MACRO_HEDGE_OVERLAY_ENABLED", True)
    _install_mock_fetch(monkeypatch, _correlation_universe())

    broker = FakeBroker(held_qty=0.0)
    model = FakeModel(prob_up=config.BUY_THRESHOLD + 0.05)

    state = _risk_off_state(net_edge_bps=25.0)
    state.pop("expected_edge_bps")
    execution.process_symbol(
        "AAPL", model, broker, {"AAPL": {"score": 4.0}}, macro_state=state
    )

    assert [order[0] for order in broker.orders] == ["PSQ"]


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
    assert decision.reason == "missing_quote"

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
