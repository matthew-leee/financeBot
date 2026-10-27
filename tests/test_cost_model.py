"""SPEC-W2-07 -- complete cost model: spread, slippage, commission, venue, AI.

The cost model is the accounting half of Wave 2's "cost honesty": every research
number must be net of the same additive formula, the AI/LLM spend is charged per
decision (not per fill), and a zero-cost model is impossible to obtain by
accident.

Required tests (exact names):
``test_additive_total_cost``, ``test_ai_cost_per_decision_amortized``,
``test_zero_cost_requires_opt_in``, ``test_symbol_specific_commission``,
``test_report_records_cost_inputs``.

Plus the spec's negative/adversarial cases: negative or NaN inputs rejected, the
``$10 order at 30 bps == $0.03`` units test, and the documented zero-notional
division behaviour.
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

import config
from src.replay import CostModel, replay_portfolio

START = pd.Timestamp("2026-01-05 14:30", tz="UTC")


def _bars(prices: list[float]) -> pd.DataFrame:
    index = pd.date_range(START, periods=len(prices), freq="h")
    return pd.DataFrame(
        {
            "open": prices,
            "high": prices,
            "low": prices,
            "close": prices,
            "volume": [1_000.0] * len(prices),
        },
        index=index,
    )


# ---------------------------------------------------------------------------
# Required: additivity + units
# ---------------------------------------------------------------------------


def test_additive_total_cost() -> None:
    model = CostModel(
        spread_bps=10.0,
        commission_bps=2.0,
        slippage_bps=3.0,
        venue_fee_bps=1.0,
    )
    notional = 100_000.0

    # 10 (full spread) + 2 (commission/side) + 3 (slippage/side) + 1 (venue/side)
    assert model.total_cost_bps("AAA", notional) == pytest.approx(16.0)
    assert model.total_cost_usd("AAA", notional) == pytest.approx(160.0)
    # The dollar amount is exactly the sum of the individual legs.
    legs = (
        model.spread_bps * notional / 10_000.0
        + model.commission_bps_for("AAA") * notional / 10_000.0
        + model.slippage_bps_for("AAA", notional) * notional / 10_000.0
        + model.venue_fee_bps * notional / 10_000.0
    )
    assert model.total_cost_usd("AAA", notional) == pytest.approx(legs, abs=1e-12)


def test_ten_dollar_order_at_thirty_bps_costs_three_cents() -> None:
    """SPEC-W2-07 I4 units test: $10 at 30 bps all-in is exactly $0.03."""
    model = CostModel(
        spread_bps=30.0,
        commission_bps=0.0,
        slippage_bps=0.0,
        venue_fee_bps=0.0,
    )

    assert model.total_cost_usd("AAA", 10.0) == pytest.approx(0.03, abs=1e-9)


def test_each_component_moves_the_total_independently() -> None:
    base = CostModel(spread_bps=5.0, commission_bps=1.0, slippage_bps=1.0)
    richer_spread = CostModel(spread_bps=6.0, commission_bps=1.0, slippage_bps=1.0)
    richer_commission = CostModel(spread_bps=5.0, commission_bps=2.0, slippage_bps=1.0)
    richer_slippage = CostModel(spread_bps=5.0, commission_bps=1.0, slippage_bps=2.0)

    base_bps = base.total_cost_bps("AAA", 1_000.0)
    assert richer_spread.total_cost_bps("AAA", 1_000.0) == pytest.approx(base_bps + 1.0)
    assert richer_commission.total_cost_bps("AAA", 1_000.0) == pytest.approx(
        base_bps + 1.0
    )
    assert richer_slippage.total_cost_bps("AAA", 1_000.0) == pytest.approx(
        base_bps + 1.0
    )


# ---------------------------------------------------------------------------
# Required: AI spend is per decision and amortised over notional
# ---------------------------------------------------------------------------


def test_ai_cost_per_decision_amortized() -> None:
    model = CostModel(
        spread_bps=4.0,
        commission_bps=0.0,
        slippage_bps=2.0,
        ai_cost_per_decision_usd=1.0,
    )

    small = model.total_cost_bps("AAA", 100.0, include_ai_decision=True)
    large = model.total_cost_bps("AAA", 1_000_000.0, include_ai_decision=True)
    without_ai = model.total_cost_bps("AAA", 100.0, include_ai_decision=False)

    # $1 on a $100 order is 100 bps: AI dwarfs the trading cost.
    assert small == pytest.approx(6.0 + 100.0)
    assert without_ai == pytest.approx(6.0)
    # The same $1 on a $1M order is 0.01 bps: amortised, not per fill.
    assert large == pytest.approx(6.0 + 0.01)
    assert model.total_cost_usd("AAA", 100.0, include_ai_decision=True) == pytest.approx(
        0.06 + 1.0
    )
    # The AI charge is a fixed dollar amount, identical at any size.
    assert model.total_cost_usd(
        "AAA", 100.0, include_ai_decision=True
    ) - model.total_cost_usd("AAA", 100.0) == pytest.approx(1.0)
    assert model.total_cost_usd(
        "AAA", 1_000_000.0, include_ai_decision=True
    ) - model.total_cost_usd("AAA", 1_000_000.0) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Required: zero costs require an explicit opt-in
# ---------------------------------------------------------------------------


def test_zero_cost_requires_opt_in() -> None:
    # The DEFAULT model is not free: spread + slippage come from config.
    default = CostModel()
    assert default.is_zero_cost is False
    assert default.evidence_valid is True
    assert default.total_cost_usd("AAA", 1_000.0) > 0.0

    with pytest.raises(ValueError, match="all-zero"):
        CostModel(spread_bps=0.0, commission_bps=0.0, slippage_bps=0.0)

    zero = CostModel.zero_costs()
    assert zero.is_zero_cost is True
    assert zero.allow_zero_costs is True
    assert zero.evidence_valid is False
    assert zero.total_cost_usd("AAA", 1_000.0) == 0.0
    assert zero.total_cost_bps("AAA", 1_000.0) == 0.0


def test_zero_cost_replay_is_marked_as_invalid_evidence() -> None:
    bars = {"AAA": _bars([100.0, 100.0, 110.0])}
    targets = pd.DataFrame({"AAA": [1.0]}, index=[bars["AAA"].index[0]])

    zero_run = replay_portfolio(
        bars, targets, initial_cash=1_000.0, cost_model=CostModel.zero_costs()
    )
    costed_run = replay_portfolio(bars, targets, initial_cash=1_000.0)

    assert zero_run.metrics["evidence_valid"] is False
    assert zero_run.diagnostics["evidence_valid"] is False
    assert costed_run.metrics["evidence_valid"] is True
    assert costed_run.diagnostics["evidence_valid"] is True
    assert costed_run.metrics["total_costs"] > zero_run.metrics["total_costs"]


# ---------------------------------------------------------------------------
# Required: per-symbol commission (crypto vs equity)
# ---------------------------------------------------------------------------


def test_symbol_specific_commission() -> None:
    model = CostModel(
        spread_bps=0.0,
        commission_bps=config.EQUITY_COMMISSION_BPS,
        slippage_bps=0.0,
        per_symbol_commission_bps={"BTC/USD": config.CRYPTO_COMMISSION_BPS},
    )

    assert model.commission_bps_for("BTC/USD") == pytest.approx(
        config.CRYPTO_COMMISSION_BPS
    )
    assert model.commission_bps_for("SPY") == pytest.approx(config.EQUITY_COMMISSION_BPS)
    # $10k of crypto at 15 bps is $15 exactly; the same $10k of equity is free.
    assert model.total_cost_usd("BTC/USD", 10_000.0) == pytest.approx(15.0)
    assert model.total_cost_usd("SPY", 10_000.0) == pytest.approx(0.0)
    # A per-symbol override means the model is NOT a "zero cost" fixture.
    assert model.is_zero_cost is False
    assert model.evidence_valid is True


# ---------------------------------------------------------------------------
# Required: reports record the exact cost inputs
# ---------------------------------------------------------------------------


def test_report_records_cost_inputs() -> None:
    model = CostModel(
        spread_bps=7.5,
        commission_bps=1.25,
        slippage_bps=3.0,
        venue_fee_bps=0.5,
        ai_cost_per_decision_usd=0.02,
        borrow_bps_per_day=0.75,
        per_symbol_commission_bps={"BTC/USD": 15.0},
    )

    inputs = model.cost_inputs()
    # Round-trips through JSON (no NaN, no dataclass objects).
    reloaded = json.loads(json.dumps(inputs))
    assert reloaded["spread_bps"] == pytest.approx(7.5)
    assert reloaded["commission_bps"] == pytest.approx(1.25)
    assert reloaded["slippage_bps"] == pytest.approx(3.0)
    assert reloaded["venue_fee_bps"] == pytest.approx(0.5)
    assert reloaded["ai_cost_per_decision_usd"] == pytest.approx(0.02)
    assert reloaded["borrow_bps_per_day"] == pytest.approx(0.75)
    assert reloaded["per_symbol_commission_bps"] == {"BTC/USD": 15.0}
    assert reloaded["evidence_valid"] is True
    assert reloaded["currency"] == "USD"
    assert reloaded["round_trip_bps"] > 0.0

    # The replay report carries the SAME record, not a re-derived summary.
    bars = {"AAA": _bars([100.0, 100.0, 110.0])}
    targets = pd.DataFrame({"AAA": [1.0]}, index=[bars["AAA"].index[0]])
    result = replay_portfolio(
        bars, targets, initial_cash=10_000.0, cost_model=model
    )
    assert result.diagnostics["cost_inputs"] == inputs
    assert result.metrics["evidence_valid"] is True
    assert "rate_guard_thresholds" in result.diagnostics


# ---------------------------------------------------------------------------
# Negative / adversarial
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field,value",
    [
        ("spread_bps", -1.0),
        ("commission_bps", -0.5),
        ("slippage_bps", -2.0),
        ("venue_fee_bps", -0.1),
        ("ai_cost_per_decision_usd", -1.0),
        ("borrow_bps_per_day", -0.25),
        ("safety_margin_bps", -1.0),
        ("spread_bps", float("nan")),
        ("commission_bps", float("inf")),
        ("slippage_bps", float("nan")),
    ],
)
def test_negative_or_non_finite_cost_inputs_are_rejected(field, value) -> None:
    with pytest.raises(ValueError):
        CostModel(**{field: value})


def test_negative_or_nan_notional_is_rejected() -> None:
    model = CostModel()

    with pytest.raises(ValueError):
        model.total_cost_usd("AAA", -100.0)
    with pytest.raises(ValueError):
        model.total_cost_usd("AAA", float("nan"))
    with pytest.raises(ValueError):
        model.total_cost_bps("AAA", float("inf"))
    with pytest.raises(ValueError):
        model.slippage_bps_for("AAA", -1.0)


def test_zero_notional_is_handled_and_documented() -> None:
    model = CostModel(spread_bps=4.0, ai_cost_per_decision_usd=1.0)

    # No dollar cost at all -> zero bps, not a division error.
    assert model.total_cost_usd("AAA", 0.0) == pytest.approx(0.0)
    assert model.total_cost_bps("AAA", 0.0) == 0.0
    # A remaining fixed cost has no finite bps ratio: report inf, not a lie.
    assert model.total_cost_usd("AAA", 0.0, include_ai_decision=True) == pytest.approx(1.0)
    assert model.total_cost_bps("AAA", 0.0, include_ai_decision=True) == float("inf")


def test_execution_price_pays_half_spread_plus_slippage() -> None:
    model = CostModel(spread_bps=10.0, slippage_bps=5.0, commission_bps=0.0)

    # Half of 10 bps plus 5 bps = 10 bps on each side.
    assert model.execution_price("buy", 100.0) == pytest.approx(100.10)
    assert model.execution_price("sell", 100.0) == pytest.approx(99.90)
    with pytest.raises(ValueError):
        model.execution_price("buy", 0.0)
    with pytest.raises(ValueError):
        model.execution_price("hold", 100.0)


def test_borrow_cost_is_per_day_on_notional() -> None:
    model = CostModel(
        spread_bps=1.0,
        commission_bps=0.0,
        slippage_bps=0.0,
        borrow_bps_per_day=2.0,
    )

    assert model.borrow_cost_usd(10_000.0, 3.0) == pytest.approx(6.0)
    assert model.total_cost_usd("AAA", 10_000.0, holding_days=3.0) == pytest.approx(
        1.0 + 6.0
    )
    with pytest.raises(ValueError):
        model.borrow_cost_usd(10_000.0, -1.0)


def test_deprecated_cost_helper_still_works_but_warns() -> None:
    model = CostModel(commission_bps=10.0, slippage_bps=5.0, spread_bps=3.0)

    with pytest.warns(DeprecationWarning):
        legacy = model.cost(1_000.0)

    # Legacy semantics: commission only, on the absolute notional.
    assert legacy == pytest.approx(1.0)
    assert model.total_cost_usd("AAA", 1_000.0) > legacy
