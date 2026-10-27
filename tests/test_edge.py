"""SPEC-W2-04 -- all-in net-edge hurdle + passive/marketable limit orders.

Every test here is about a decision that would have passed the old static
``max(MIN_TRADE_EDGE_BPS, ESTIMATED_ROUND_TRIP_COST_BPS)`` hurdle but must not
pass an all-in, quote-aware one -- plus the order-shape contract (entries are
LIMIT orders with a finite price; only reductions/exits may be market).

Required tests (exact names):
``test_zero_net_edge_is_rejected``, ``test_positive_net_edge_passes``,
``test_missing_quote_fails_closed``, ``test_spread_above_max_spread_blocked``,
``test_multi_day_min_edge_scaling``, ``test_limit_price_is_inside_spread``,
``test_entry_style_always_limit``, ``test_exit_is_market_and_ungated``,
``test_live_and_replay_cost_formulas_agree``, ``test_participation_cap``.

Plus the adversarial cases from the spec: crossed book (``ask < bid``), a
zero-ATR bar (the slippage floor still bites), non-positive prices, invalid
horizons/returns, and a repository scan proving no script hardcodes its own
30/50 bps round-trip assumption outside ``config.py``.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from src.edge import (
    EdgeBreakdown,
    SymbolCostModel,
    all_in_round_trip_cost_bps,
    cap_quantity_by_participation,
    evaluate_net_edge,
    slippage_bps_one_way,
)
from src.replay import CostModel
from src.tactical_executor import (
    TacticalSignal,
    convert_weight_delta_to_order_intent,
)
from tests.test_horizon_edge_gate import (
    _SpreadStore,
    _TelemetryBroker,
    _alloc,
    _buy,
    _executor,
    _target,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# A 5 bps quoted spread around a $100 mid.
MID = 100.0
BID = MID * (1.0 - 5.0 / 2.0 / 10_000.0)
ASK = MID * (1.0 + 5.0 / 2.0 / 10_000.0)


class _Snap:
    """Minimal portfolio snapshot double for intent conversion."""

    def __init__(self, *, equity: float = 1_000.0, weight: float = 0.0) -> None:
        self.equity = equity
        self._weight = weight

    def weight(self, symbol: str) -> float:
        return self._weight


def _signal(*, limit_price: float | None = None, urgency: float = 0.2) -> TacticalSignal:
    return TacticalSignal(
        symbol="AAA",
        action="buy",
        urgency=urgency,
        confidence=1.0,
        limit_price=limit_price,
        reason="test signal",
    )


def _edge(**overrides):
    params = dict(
        expected_return=0.0050,
        horizon_days=1,
        reference_price=MID,
        bid=BID,
        ask=ASK,
        atr_bps=None,
        urgency=0.2,
        symbol="AAA",
    )
    params.update(overrides)
    return evaluate_net_edge(**params)


# ---------------------------------------------------------------------------
# Required: the hurdle itself
# ---------------------------------------------------------------------------


def test_zero_net_edge_is_rejected() -> None:
    # Default equity costs: spread 5 + slippage 2*2 + safety 5 = 14 bps.
    # A 14 bps expected return therefore nets EXACTLY zero -- and exactly
    # break-even is not worth the risk, so it is blocked.
    breakdown = _edge(expected_return=14.0 / 10_000.0)

    assert breakdown.all_in_cost_bps == pytest.approx(14.0)
    assert breakdown.net_edge_bps == pytest.approx(0.0)
    assert breakdown.allowed is False
    assert "net_edge_not_positive" in breakdown.reasons


def test_positive_net_edge_passes() -> None:
    breakdown = _edge(expected_return=0.0050)  # 50 bps

    assert isinstance(breakdown, EdgeBreakdown)
    assert breakdown.allowed is True
    assert breakdown.expected_return_bps == pytest.approx(50.0)
    assert breakdown.half_spread_bps == pytest.approx(2.5)
    assert breakdown.commission_bps_round_trip == pytest.approx(0.0)
    assert breakdown.slippage_bps_round_trip == pytest.approx(4.0)
    assert breakdown.safety_margin_bps == pytest.approx(config.TRADE_SAFETY_MARGIN_BPS)
    assert breakdown.all_in_cost_bps == pytest.approx(14.0)
    assert breakdown.net_edge_bps == pytest.approx(36.0)
    assert breakdown.order_style == "limit"
    # The chosen style is reported as a diagnostic reason on a pass.
    assert breakdown.reasons in {("passive_limit",), ("marketable_limit",)}


def test_missing_quote_fails_closed() -> None:
    breakdown = _edge(bid=None, ask=None)

    assert breakdown.allowed is False
    assert "missing_quote" in breakdown.reasons
    assert breakdown.limit_price_buy is None
    assert breakdown.limit_price_sell is None


def test_executor_refuses_entry_when_quote_and_spread_missing(tmp_path) -> None:
    """The EXECUTOR adapter must not synthesize a book from a missing quote.

    The retired adapter fabricated ``last_price +/- MAX_SPREAD_BPS/2`` when both
    ``bid``/``ask`` and ``spread_bps`` were absent, which let a 500 bps expected
    return pass the hurdle on an untradeable venue (reviewer probe:
    ``source=missing_spread_penalty, allowed=True``). Unknown quotes now reach
    ``evaluate_net_edge`` as missing and the entry is REFUSED.
    """
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})  # 500 bps
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _SpreadStore(spread_bps=0.0, spread_missing=True),
    )

    assert _buy(executor, matrix) is None

    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "missing_quote" in breakdown.reasons
    assert breakdown.limit_price_buy is None
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "missing_quote"


def test_executor_refuses_entry_when_spread_is_nan_not_flagged(tmp_path) -> None:
    """A NaN ``spread_bps`` is missing even without the ``_missing`` flag."""
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _SpreadStore(spread_bps=float("nan"), spread_missing=False),
    )

    assert _buy(executor, matrix) is None
    assert "missing_quote" in executor._last_edge_breakdown["AAA"].reasons
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "missing_quote"


def test_spread_above_max_spread_blocked() -> None:
    # A 30 bps quoted spread: the edge (300 bps) still clears the all-in cost,
    # so ONLY the hard spread veto can block it -- and it must.
    wide_bid = MID * (1.0 - 30.0 / 2.0 / 10_000.0)
    wide_ask = MID * (1.0 + 30.0 / 2.0 / 10_000.0)
    breakdown = _edge(
        expected_return=0.0300, bid=wide_bid, ask=wide_ask
    )

    assert breakdown.all_in_cost_bps < breakdown.expected_return_bps
    assert breakdown.allowed is False
    assert "spread_above_max" in breakdown.reasons


def test_multi_day_min_edge_scaling() -> None:
    # 30 bps over 4 days: the per-day floor needs 10 * 4 = 40 bps.
    breakdown = _edge(expected_return=0.0030, horizon_days=4)

    assert breakdown.allowed is False
    assert "below_min_edge" in breakdown.reasons

    # 40 bps over the same horizon is the boundary and passes on edge terms.
    boundary = _edge(expected_return=0.0040, horizon_days=4)
    assert boundary.allowed is True


# ---------------------------------------------------------------------------
# Required: limit prices + order style
# ---------------------------------------------------------------------------


def test_limit_price_is_inside_spread() -> None:
    passive = _edge(urgency=0.10)  # below URGENCY_MARKETABLE_THRESHOLD
    assert passive.reasons == ("passive_limit",)
    assert BID - 1e-9 <= passive.limit_price_buy <= MID
    assert MID <= passive.limit_price_sell <= ASK + 1e-9

    marketable = _edge(urgency=0.99)
    assert marketable.reasons == ("marketable_limit",)
    # Marketable never crosses through the far touch.
    assert passive.limit_price_buy <= marketable.limit_price_buy <= ASK + 1e-9
    assert BID - 1e-9 <= marketable.limit_price_sell <= passive.limit_price_sell

    # A wide (but still legal) spread never justifies crossing it: the order is
    # posted passively even at maximum urgency.
    wide_bid = MID * (1.0 - 12.0 / 2.0 / 10_000.0)
    wide_ask = MID * (1.0 + 12.0 / 2.0 / 10_000.0)
    wide = _edge(
        urgency=1.0, bid=wide_bid, ask=wide_ask, expected_return=0.0050
    )
    assert wide.reasons == ("passive_limit",)
    assert wide.limit_price_buy < MID


def test_entry_style_always_limit() -> None:
    # No signal limit price, no edge breakdown: still a finite LIMIT price.
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.10,
        snapshot=_Snap(),
        latest_price=MID,
        signal=_signal(),
    )

    assert intent is not None
    assert intent.order_style == "limit"
    assert intent.limit_price is not None
    assert intent.limit_price > 0.0
    assert intent.reduce_only is False

    # With an edge breakdown the limit price comes from the quote shape.
    breakdown = _edge(urgency=0.10)
    shaped = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.10,
        snapshot=_Snap(),
        latest_price=MID,
        signal=_signal(),
        edge=breakdown,
    )
    assert shaped is not None
    assert shaped.order_style == "limit"
    assert shaped.limit_price == pytest.approx(breakdown.limit_price_buy)
    assert shaped.post_only is True

    # An explicit venue/signal limit price wins (passive crypto entry).
    explicit = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.10,
        snapshot=_Snap(),
        latest_price=MID,
        signal=_signal(limit_price=99.5),
        edge=breakdown,
    )
    assert explicit is not None
    assert explicit.limit_price == pytest.approx(99.5)


def test_exit_is_market_and_ungated() -> None:
    # No edge, no horizon, a missing quote: an exit is STILL allowed.
    exit_breakdown = _edge(
        expected_return=None,
        horizon_days=None,
        bid=None,
        ask=None,
        reduce_only=True,
    )
    assert exit_breakdown.allowed is True
    assert exit_breakdown.order_style == "market"
    assert "reduce_only" in exit_breakdown.reasons

    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=-0.10,  # cut a 0.20 long down to 0.10
        snapshot=_Snap(weight=0.20),
        latest_price=MID,
        signal=_signal(),
    )
    assert intent is not None
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.limit_price is None


# ---------------------------------------------------------------------------
# Required: shared cost formula + participation cap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spread_bps,commission_bps,venue_bps,atr_bps,symbol",
    [
        (2.0, config.EQUITY_COMMISSION_BPS, 0.0, None, "AAA"),
        (5.0, config.EQUITY_COMMISSION_BPS, 0.0, 0.0, "AAA"),
        (12.5, config.EQUITY_COMMISSION_BPS, 1.5, 40.0, "AAA"),
        (5.0, config.CRYPTO_COMMISSION_BPS, 0.0, 250.0, "BTC/USD"),
        (20.0, 2.5, 0.75, 900.0, "XYZ"),
    ],
)
def test_live_and_replay_cost_formulas_agree(
    spread_bps: float,
    commission_bps: float,
    venue_bps: float,
    atr_bps: float | None,
    symbol: str,
) -> None:
    live_costs = SymbolCostModel(
        commission_bps=commission_bps,
        venue_fee_bps=venue_bps,
        per_symbol_commission_bps={},
    )
    half = spread_bps / 2.0 / 10_000.0
    breakdown = evaluate_net_edge(
        expected_return=0.0500,
        horizon_days=1,
        reference_price=MID,
        bid=MID * (1.0 - half),
        ask=MID * (1.0 + half),
        atr_bps=atr_bps,
        urgency=0.2,
        symbol=symbol,
        costs=live_costs,
    )
    replay_costs = CostModel(
        spread_bps=spread_bps,
        commission_bps=commission_bps,
        slippage_bps=live_costs.slippage_bps_one_way(atr_bps),
        venue_fee_bps=venue_bps,
        safety_margin_bps=live_costs.safety_margin_bps,
    )

    assert replay_costs.round_trip_cost_bps(symbol) == pytest.approx(
        breakdown.all_in_cost_bps, abs=1e-9
    )
    assert replay_costs.round_trip_bps == pytest.approx(
        breakdown.all_in_cost_bps, abs=1e-9
    )
    # And the same additive formula is what both of them call.
    assert all_in_round_trip_cost_bps(
        spread_bps=spread_bps,
        commission_bps_per_side=commission_bps,
        slippage_bps_per_side=live_costs.slippage_bps_one_way(atr_bps),
        safety_margin_bps=live_costs.safety_margin_bps,
        venue_fee_bps_per_side=venue_bps,
    ) == pytest.approx(breakdown.all_in_cost_bps, abs=1e-9)


def test_participation_cap() -> None:
    assert cap_quantity_by_participation(100.0, 1_000.0) == pytest.approx(20.0)
    assert cap_quantity_by_participation(100.0, 100.0, 0.02) == pytest.approx(2.0)
    # A known zero volume absorbs nothing; an unknown volume cannot be capped.
    assert cap_quantity_by_participation(100.0, 0.0) == 0.0
    assert cap_quantity_by_participation(100.0, None) == pytest.approx(100.0)
    assert cap_quantity_by_participation(100.0, float("nan")) == pytest.approx(100.0)

    # Wired through the intent: the hard MAX_POSITION_SIZE cap allows $5 at
    # $100 (0.05 shares), but a 1-share bar only absorbs 2% (0.02 shares).
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.10,
        snapshot=_Snap(equity=1_000.0),
        latest_price=MID,
        signal=_signal(),
        bar_volume=1.0,
    )
    assert intent is not None
    assert intent.quantity == pytest.approx(1.0 * config.MAX_PARTICIPATION_PCT)
    assert intent.quantity <= 1.0 * config.MAX_PARTICIPATION_PCT + 1e-12
    # The hard per-order notional guardrail still holds alongside it.
    assert intent.quantity * MID <= config.MAX_POSITION_SIZE + 1e-9

    # Unknown volume leaves the notional cap (and only that) in force.
    uncapped = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.10,
        snapshot=_Snap(equity=1_000.0),
        latest_price=MID,
        signal=_signal(),
    )
    assert uncapped is not None
    assert uncapped.quantity * MID <= config.MAX_POSITION_SIZE + 1e-9
    assert uncapped.quantity > intent.quantity


# ---------------------------------------------------------------------------
# Adversarial / edge cases
# ---------------------------------------------------------------------------


def test_crossed_quote_is_blocked() -> None:
    breakdown = _edge(bid=ASK, ask=BID)  # ask < bid

    assert breakdown.allowed is False
    assert "crossed_quote" in breakdown.reasons


@pytest.mark.parametrize("age", [None, config.MAX_DATA_STALENESS_SECONDS + 1.0])
def test_stale_or_unknown_quote_age_fails_closed(age) -> None:
    breakdown = _edge(quote_age_seconds=age)

    assert breakdown.allowed is False
    assert "stale_quote" in breakdown.reasons


def test_quote_exactly_at_staleness_limit_is_fresh() -> None:
    breakdown = _edge(quote_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS))

    assert breakdown.allowed is True


@pytest.mark.parametrize("reference_price", [0.0, -100.0, float("nan"), float("inf")])
def test_non_positive_or_non_finite_reference_price_is_blocked(reference_price) -> None:
    breakdown = _edge(reference_price=reference_price)

    assert breakdown.allowed is False
    assert "invalid_reference_price" in breakdown.reasons


@pytest.mark.parametrize("bad_bid,bad_ask", [(0.0, ASK), (BID, -1.0), (float("nan"), ASK)])
def test_non_positive_or_nan_quote_legs_are_missing(bad_bid, bad_ask) -> None:
    breakdown = _edge(bid=bad_bid, ask=bad_ask)

    assert breakdown.allowed is False
    assert "missing_quote" in breakdown.reasons


def test_zero_atr_still_pays_the_slippage_floor() -> None:
    breakdown = _edge(atr_bps=0.0)

    assert breakdown.slippage_bps_round_trip == pytest.approx(
        2.0 * config.SLIPPAGE_MIN_BPS
    )
    assert breakdown.slippage_bps_round_trip > 0.0
    assert slippage_bps_one_way(0.0) == pytest.approx(config.SLIPPAGE_MIN_BPS)
    assert slippage_bps_one_way(None) == pytest.approx(config.SLIPPAGE_MIN_BPS)


def test_volatility_scaled_slippage_grows_with_atr() -> None:
    calm = _edge(atr_bps=10.0)
    wild = _edge(atr_bps=500.0)

    assert slippage_bps_one_way(500.0) == pytest.approx(
        config.SLIPPAGE_ATR_COEFF * 500.0
    )
    assert wild.slippage_bps_round_trip > calm.slippage_bps_round_trip
    assert wild.all_in_cost_bps > calm.all_in_cost_bps


@pytest.mark.parametrize("bad_horizon", [None, 0, -3, 2.5, True])
def test_invalid_horizon_fails_closed(bad_horizon) -> None:
    breakdown = _edge(horizon_days=bad_horizon)

    assert breakdown.allowed is False
    assert "invalid_horizon" in breakdown.reasons


@pytest.mark.parametrize(
    "bad_return", [None, float("nan"), float("inf"), float("-inf"), -0.004]
)
def test_invalid_expected_return_fails_closed(bad_return) -> None:
    breakdown = _edge(expected_return=bad_return)

    assert breakdown.allowed is False


def test_short_direction_negates_the_edge() -> None:
    # +500 bps for a long is -500 bps of edge for a short.
    breakdown = _edge(expected_return=0.05, direction=-1.0)

    assert breakdown.expected_return_bps == pytest.approx(-500.0)
    assert breakdown.allowed is False

    # -500 bps for a long is +500 bps of edge for a short: allowed.
    profitable_short = _edge(expected_return=-0.05, direction=-1.0)
    assert profitable_short.expected_return_bps == pytest.approx(500.0)
    assert profitable_short.allowed is True


def test_crypto_commission_round_trip_is_doubled() -> None:
    crypto = _edge(
        symbol="BTC/USD",
        costs=SymbolCostModel(
            per_symbol_commission_bps={"BTC/USD": config.CRYPTO_COMMISSION_BPS}
        ),
    )
    equity = _edge(symbol="AAA")

    assert crypto.commission_bps_round_trip == pytest.approx(
        2.0 * config.CRYPTO_COMMISSION_BPS
    )
    assert crypto.commission_bps_round_trip > equity.commission_bps_round_trip


def test_venue_fee_and_safety_margin_are_both_charged() -> None:
    base = _edge()
    with_venue = _edge(costs=SymbolCostModel(venue_fee_bps=3.0))
    with_margin = _edge(costs=SymbolCostModel(safety_margin_bps=12.0))

    assert with_venue.all_in_cost_bps == pytest.approx(base.all_in_cost_bps + 6.0)
    assert with_margin.all_in_cost_bps == pytest.approx(base.all_in_cost_bps + 7.0)


def test_symbol_cost_model_rejects_negative_or_nan_inputs() -> None:
    with pytest.raises(ValueError):
        SymbolCostModel(commission_bps=-1.0)
    with pytest.raises(ValueError):
        SymbolCostModel(slippage_min_bps=float("nan"))
    with pytest.raises(ValueError):
        SymbolCostModel(k_atr=-0.1)
    with pytest.raises(ValueError):
        all_in_round_trip_cost_bps(
            spread_bps=-1.0,
            commission_bps_per_side=0.0,
            slippage_bps_per_side=0.0,
        )
    with pytest.raises(ValueError):
        cap_quantity_by_participation(-1.0, 100.0)


def test_edge_breakdown_serialises_for_telemetry() -> None:
    payload = _edge().as_dict()

    assert payload["order_style"] == "limit"
    assert payload["allowed"] is True
    assert payload["net_edge_bps"] == pytest.approx(36.0)
    assert isinstance(payload["reasons"], list)


# ---------------------------------------------------------------------------
# Single source of truth for cost numbers
# ---------------------------------------------------------------------------

_COST_ASSIGNMENT = re.compile(
    r"(?i)\b(?:commission|slippage|spread|venue_fee|fee|ai_cost|cost)"
    r"[a-z0-9_]*\s*(?::\s*[A-Za-z_][A-Za-z0-9_\.\[\]| ]*)?=\s*(?:30|50)(?:\.0)?\b"
)


def test_hardcoded_cost_scanner_bites() -> None:
    """The scan below is only meaningful if its pattern actually matches."""
    assert _COST_ASSIGNMENT.search("commission_bps = 30.0")
    assert _COST_ASSIGNMENT.search("SLIPPAGE_BPS: float = 50")
    assert not _COST_ASSIGNMENT.search("slippage_min_bps=config.SLIPPAGE_MIN_BPS")
    assert not _COST_ASSIGNMENT.search("cost = spread + 2.0 * commission")


def test_no_hardcoded_30_50_bps_cost_constants_outside_config() -> None:
    """SPEC-W2-04/07: every venue cost number lives in ``config.py``."""
    sources = sorted((PROJECT_ROOT / "src").glob("*.py"))
    sources += [PROJECT_ROOT / "backtest.py", PROJECT_ROOT / "research_replay.py"]
    offenders: list[str] = []
    for path in sources:
        if path.name == "config.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            if _COST_ASSIGNMENT.search(line):
                offenders.append(f"{path.relative_to(PROJECT_ROOT)}:{number}: {line.strip()}")
    assert offenders == [], "hardcoded 30/50 bps cost constants found: " + "; ".join(
        offenders
    )


def test_broker_refuses_a_limit_order_without_a_price() -> None:
    """SPEC-W2-04: the broker never downgrades a price-less limit to a market.

    ``Broker.__new__`` skips credential/client setup: the refusal happens BEFORE
    any venue call, which is exactly what is being proved.
    """
    from src.broker import Broker

    broker = Broker.__new__(Broker)
    base = {
        "symbol": "AAA",
        "side": "buy",
        "quantity": 1.0,
        "order_style": "limit",
        "limit_price": None,
    }

    assert broker.submit_order_intent(SimpleNamespace(**base), "cid") is None
    for bad_price in (0.0, -1.0, float("nan"), float("inf"), "abc"):
        intent = SimpleNamespace(**{**base, "limit_price": bad_price})
        assert broker.submit_order_intent(intent, "cid") is None

    # An unknown order style is refused rather than silently routed as market.
    unknown = SimpleNamespace(**{**base, "order_style": "notional", "limit_price": 100.0})
    assert broker.submit_order_intent(unknown, "cid") is None
