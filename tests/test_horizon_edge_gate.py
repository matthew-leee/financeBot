"""SPEC-W1-08 (P0-A) -- horizon-compatible edge gate + fresh order price.

Required tests:

* ``::test_one_day_horizon_hurdle_is_cost_plus_once_per_trade`` -- the fixed
  edge floor is charged once per round trip (SPEC-W7-01 item 7), so the static
  hurdle is ``20 + max(15, 1.5 * days)`` bps.
* ``::test_multi_day_horizon_scales_min_edge`` -- a 30bps edge over 4 days is
  blocked (static hurdle = ``20 + max(15, 6) = 35``).
* ``::test_missing_horizon_fails_closed`` -- no/invalid ``horizon_days`` => no
  entry (never a silent ``horizon_days=1``).
* ``::test_stale_allocation_as_of_fails_closed`` -- ``as_of`` older than
  ``ALLOCATION_STALE_SECONDS`` => no entry.
* ``::test_exit_never_gated_by_horizon`` -- a reduction with a missing horizon
  is still allowed.

Plus the price-freshness half of P0-A (invariant I4): the order price must come
from the freshest knowable bar, may fall back to a daily close ONLY while that
close is within ``MAX_DATA_STALENESS_SECONDS``, and every decision reports the
source + age used.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import config
from src.data import FeatureSnapshot, PointInTimeFeatureStore, PointInTimeRecord
from src.fifo import FIFOInventory
from src.guardrails import (
    RiskLimits,
    RiskState,
    RiskStateMachine,
    clamp_position_size,
)
from src.portfolio_manager import PortfolioManager
from src.strategist import AllocationMatrix, TargetAllocation
from src.tactical_executor import (
    TacticalExecutor,
    _edge_hurdle_bps,
    _expected_edge_bps,
    compute_tactical_signal,
)
from tests.conftest import FakeBrokerPosition, MockBroker

NOW = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------

class _TelemetryBroker(MockBroker):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = 0
        self.api_error_rate = 0.0


class _Store:
    """Intraday snapshot double + optional point-in-time close records."""

    def __init__(
        self,
        *,
        price: float = 100.0,
        price_age_seconds: float = 0.0,
        price_available_at: datetime | None = None,
        records: list[PointInTimeRecord] | None = None,
        lineage: dict | None = None,
        quote_price: float | None = None,
    ) -> None:
        self._price = price
        # The book is a SEPARATE series from the close: it keeps a real 5 bps
        # quote alive even when the double's ``last_price`` is broken (NaN/inf),
        # which is exactly the daily-close-fallback scenario.
        self._quote_price = price if quote_price is None else quote_price
        self._price_age_seconds = price_age_seconds
        self._price_available_at = price_available_at
        self._lineage = lineage or {}
        self._by_key = {
            (rec.source, rec.entity_id, rec.field, rec.event_time, rec.revision_id): rec
            for rec in (records or [])
        }

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        rows = {}
        half_spread = 5.0 / 2.0 / 10_000.0  # a 5 bps book
        for sym in symbols:
            row: dict = {
                "last_price": self._price,
                # A REAL book: the net-edge hurdle only accepts explicit
                # bid/ask plus the quote's own age (SPEC-W2-04 I3).
                "bid": self._quote_price * (1.0 - half_spread),
                "ask": self._quote_price * (1.0 + half_spread),
                "quote_age_seconds": 0.0,
                "spread_bps": 5.0,
                "vwap_distance": 0.0,
                "order_flow_imbalance": 0.0,
                "volume_percentile": 0.5,
            }
            if self._price_age_seconds is not None:
                row["price_age_seconds"] = self._price_age_seconds
            if self._price_available_at is not None:
                row["last_price_available_at"] = self._price_available_at
            rows[sym] = row
        return FeatureSnapshot(
            frame=pd.DataFrame.from_dict(rows, orient="index"),
            as_of=as_of,
            horizon="intraday",
            lineage=dict(self._lineage),
        )


class _Strategist:
    def __init__(self, matrix: AllocationMatrix) -> None:
        self._matrix = matrix
        self.model_registry = _ValidRegistry()

    def generate_allocation(self, *, as_of):
        return self._matrix


class _ValidRegistry:
    """In-memory ``ModelRegistry`` double: ``verify()`` always succeeds.

    ``TacticalExecutor`` requires a registry with a callable ``verify()``
    (SPEC-W1-07), so every construction in this module supplies one.
    """

    def verify(self, required_roles) -> None:
        return None


def _target(
    symbol: str = "AAA",
    *,
    target_weight: float = 0.10,
    expected_return: float | None = 0.05,
    horizon_days: int = 1,
    as_of: datetime | None = NOW,
) -> TargetAllocation:
    band = max(abs(target_weight) * 0.25, 0.005)
    return TargetAllocation(
        symbol=symbol,
        target_weight=target_weight,
        min_weight=target_weight - band,
        max_weight=target_weight + band,
        direction_bias="long" if target_weight > 0 else "flat",
        volatility_ceiling=0.12,
        rebalance_priority=abs(target_weight),
        horizon_days=horizon_days,
        as_of=as_of if as_of is not None else NOW,
        expected_return=expected_return,
    )


def _alloc(rows: dict, *, as_of: datetime | None = NOW) -> AllocationMatrix:
    return AllocationMatrix(
        as_of=as_of,
        rows=rows,
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )


def _write_complete_curve(path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for hours_ago in (48, config.ROLLING_PNL_WINDOW_HOURS):
            fh.write(
                json.dumps(
                    {
                        "ts": (NOW - timedelta(hours=hours_ago)).isoformat(),
                        "equity": 1000.0,
                    }
                )
                + "\n"
            )


def _executor(tmp_path, broker, matrix, store, *, positions=None, prime=True):
    if positions is not None:
        broker.set_positions(positions)
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    curve_path = str(tmp_path / "equity_curve.jsonl")
    _write_complete_curve(curve_path)
    executor = TacticalExecutor(
        strategist=_Strategist(matrix),
        portfolio_manager=pm,
        feature_store=store,
        risk_machine=risk,
        broker=broker,
        equity_curve_path=curve_path,
    )
    if prime:
        executor.build_risk_metrics(pm.snapshot(), [], now=NOW)
    return executor, pm, risk


def _buy(executor, matrix, *, now: datetime = NOW, symbol: str = "AAA"):
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    return executor.process_symbol(
        symbol=symbol, allocation=matrix, risk_decision=decision, now=now
    )


# ---------------------------------------------------------------------------
# Hurdle arithmetic
# ---------------------------------------------------------------------------

def test_edge_hurdle_is_once_per_trade_plus_opportunity_carry() -> None:
    # SPEC-W7-01 item 7: cost + max(15 bps once, 1.5 bps/day carry).
    one_off = max(
        config.MIN_TRADE_EDGE_BPS, config.OPPORTUNITY_CARRY_BPS_DAY * 1
    )
    assert _edge_hurdle_bps(1) == pytest.approx(
        config.ESTIMATED_ROUND_TRIP_COST_BPS + one_off
    )
    # 1.5 * 4 = 6 < 15: the once-per-trade floor still dominates.
    assert _edge_hurdle_bps(4) == pytest.approx(
        config.ESTIMATED_ROUND_TRIP_COST_BPS + config.MIN_TRADE_EDGE_BPS
    )
    # 20 days: carry (30) now exceeds the one-off floor.
    assert _edge_hurdle_bps(20) == pytest.approx(
        config.ESTIMATED_ROUND_TRIP_COST_BPS
        + config.OPPORTUNITY_CARRY_BPS_DAY * 20
    )


def test_expected_edge_is_return_in_basis_points() -> None:
    assert _expected_edge_bps(0.002, 1) == pytest.approx(20.0)
    assert _expected_edge_bps(0.01, 5) == pytest.approx(100.0)
    with pytest.raises(TypeError):
        _expected_edge_bps(None, 1)


# ---------------------------------------------------------------------------
# Required: horizon-compatible gate
# ---------------------------------------------------------------------------

def test_one_day_horizon_hurdle_is_cost_plus_once_per_trade(tmp_path) -> None:
    # 40 bps over 1 day clears the static 20 + 15 = 35 bps floor.
    matrix = _alloc({"AAA": _target(expected_return=0.0040, horizon_days=1)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    intent = _buy(executor, matrix)

    assert intent is not None and intent.side == "buy"


def test_multi_day_horizon_scales_min_edge(tmp_path, capsys) -> None:
    # 30 bps over 4 days: 20 static cost + max(15, 6) = 35 bps -> blocked.
    matrix = _alloc({"AAA": _target(expected_return=0.0030, horizon_days=4)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    intent = _buy(executor, matrix)

    assert intent is None
    out = capsys.readouterr().out
    assert "expected_edge_bps=30.0" in out
    assert "required_edge_bps=35.0" in out
    assert "horizon_days=4" in out


def test_multi_day_horizon_above_scaled_hurdle_passes(tmp_path) -> None:
    matrix = _alloc({"AAA": _target(expected_return=0.0060, horizon_days=4)})  # 60bps
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    intent = _buy(executor, matrix)

    assert intent is not None


def test_missing_horizon_fails_closed(tmp_path, capsys) -> None:
    # A duck-typed row with no `horizon_days` at all (legacy / corrupted row).
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=0.10,
        min_weight=0.0,
        max_weight=0.15,
        expected_return=0.10,
        as_of=NOW,
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    intent = _buy(executor, matrix)

    assert intent is None
    assert "missing/invalid horizon_days" in capsys.readouterr().out


@pytest.mark.parametrize("bad_horizon", [0, -1, True, False, "5", 1.5, None])
def test_invalid_horizon_fails_closed(tmp_path, bad_horizon) -> None:
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=0.10,
        min_weight=0.0,
        max_weight=0.15,
        expected_return=0.10,
        as_of=NOW,
        horizon_days=bad_horizon,
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is None


def test_stale_allocation_as_of_fails_closed(tmp_path, capsys) -> None:
    stale_as_of = NOW - timedelta(seconds=config.ALLOCATION_STALE_SECONDS + 1)
    matrix = _alloc({"AAA": _target(as_of=stale_as_of)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    intent = _buy(executor, matrix)

    assert intent is None
    assert "stale allocation as_of" in capsys.readouterr().out


def test_allocation_as_of_exactly_at_staleness_limit_still_passes(tmp_path) -> None:
    boundary = NOW - timedelta(seconds=config.ALLOCATION_STALE_SECONDS)
    matrix = _alloc({"AAA": _target(as_of=boundary)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is not None


def test_missing_allocation_as_of_fails_closed(tmp_path, capsys) -> None:
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=0.10,
        min_weight=0.0,
        max_weight=0.15,
        expected_return=0.10,
        horizon_days=1,
    )
    matrix = _alloc({"AAA": row}, as_of=None)
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is None
    assert "missing allocation as_of" in capsys.readouterr().out


def test_target_as_of_wins_over_allocation_as_of(tmp_path) -> None:
    # A fresh matrix carrying an old row is stale: the row's own stamp rules.
    matrix = _alloc(
        {"AAA": _target(as_of=NOW - timedelta(seconds=config.ALLOCATION_STALE_SECONDS + 5))},
        as_of=NOW,
    )
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is None


@pytest.mark.parametrize("bad_return", [None, float("nan"), float("inf"), float("-inf"), -0.004])
def test_non_finite_or_negative_edge_fails_closed(tmp_path, bad_return) -> None:
    matrix = _alloc({"AAA": _target(expected_return=bad_return)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is None


def test_edge_gate_telemetry_reports_both_numbers_on_pass(tmp_path, capsys) -> None:
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=2)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is not None

    out = capsys.readouterr().out
    assert "edge gate PASS AAA" in out
    assert "expected_edge_bps=500.0" in out
    assert "required_edge_bps=35.0" in out
    assert "horizon_days=2" in out


def test_edge_gate_telemetry_reports_both_numbers_on_failure(tmp_path, capsys) -> None:
    # 25 bps over 3 days vs 20 static cost + max(15, 4.5) = 35 bps.
    matrix = _alloc({"AAA": _target(expected_return=0.0025, horizon_days=3)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is None

    out = capsys.readouterr().out
    assert "skip entry AAA" in out
    assert "expected_edge_bps=25.0" in out
    assert "required_edge_bps=35.0" in out


# ---------------------------------------------------------------------------
# SPEC-W2-04: the ALL-IN net-edge hurdle supersedes the static cost estimate
# ---------------------------------------------------------------------------


class _SpreadStore(_Store):
    """`_Store` with a deliberately wide (or missing) quoted spread."""

    def __init__(self, *, spread_bps: float, spread_missing: bool = False, **kwargs) -> None:
        super().__init__(**kwargs)
        self.spread_bps = float(spread_bps)
        self.spread_missing = spread_missing

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        snapshot = super().build_intraday_snapshot(
            symbols=symbols, as_of=as_of, lookback_minutes=lookback_minutes
        )
        frame = snapshot.frame
        frame["spread_bps"] = self.spread_bps
        frame["spread_bps_missing"] = 1.0 if self.spread_missing else 0.0
        # ``_SpreadStore`` simulates a venue quoting ``spread_bps`` by writing a
        # REAL bid/ask pair around the price: after SPEC-W2-04 I3 the stored
        # spread alone is no longer an executable book. A missing/degenerate
        # spread writes NaN legs plus the ``*_missing`` indicators instead.
        usable = not self.spread_missing and math.isfinite(self.spread_bps) and self.spread_bps > 0.0
        if usable:
            half = self.spread_bps / 2.0 / 10_000.0
            frame["bid"] = self._price * (1.0 - half)
            frame["ask"] = self._price * (1.0 + half)
            frame["bid_missing"] = 0.0
            frame["ask_missing"] = 0.0
            frame["quote_age_seconds"] = 0.0
        else:
            frame["bid"] = float("nan")
            frame["ask"] = float("nan")
            frame["bid_missing"] = 1.0
            frame["ask_missing"] = 1.0
            frame["quote_age_seconds"] = 0.0
        return snapshot


def test_all_in_cost_widens_the_hurdle_beyond_the_static_estimate(
    tmp_path, capsys
) -> None:
    # 30 bps of edge clears the static 35 bps? No -- and a 22 bps quoted
    # spread makes the live requirement 31 all-in + 15 once-per-trade = 46 bps,
    # so the entry is refused (SPEC-W2-04 I1 / SPEC-W7-01 item 7).
    matrix = _alloc({"AAA": _target(expected_return=0.0030, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _SpreadStore(spread_bps=22.0),
    )

    assert _buy(executor, matrix) is None
    out = capsys.readouterr().out
    assert "expected_edge_bps=30.0" in out
    assert "required_edge_bps=46.0" in out
    assert "all_in_cost_bps=31.0" in out
    assert "net_edge_bps=-1.0" in out
    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "net_edge_not_positive" in breakdown.reasons


def test_tight_spread_keeps_the_static_hurdle_and_records_the_breakdown(
    tmp_path,
) -> None:
    matrix = _alloc({"AAA": _target(expected_return=0.0040, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _SpreadStore(spread_bps=5.0),
    )

    assert _buy(executor, matrix) is not None
    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.all_in_cost_bps == pytest.approx(14.0)
    assert breakdown.net_edge_bps == pytest.approx(26.0)
    assert breakdown.order_style == "limit"
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "quote"


def test_missing_quote_refuses_the_entry_and_never_prices_a_synthetic_book(
    tmp_path, capsys
) -> None:
    # A venue that reports no quote at all must NOT be costed with a synthesized
    # maximum-spread book: the executor refuses the entry with ``missing_quote``
    # (SPEC-W2-04 I3). The same 40 bps edge still passes on a real 5 bps quote.
    matrix = _alloc({"AAA": _target(expected_return=0.0040, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _SpreadStore(spread_bps=0.0, spread_missing=True),
    )

    assert _buy(executor, matrix) is None
    out = capsys.readouterr().out
    assert "quote_source=missing_quote" in out
    assert "reasons=missing_quote" in out
    assert "skip entry AAA: edge gate" in out
    assert executor._last_edge_breakdown["AAA"].allowed is False
    # Confirm the OLD synthetic fallback is gone (it would have priced a book).
    assert "missing_spread_penalty" not in out
    # Control: the SAME edge passes on a genuinely tight quote.
    control, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _SpreadStore(spread_bps=5.0),
    )
    assert _buy(control, matrix) is not None


# ---------------------------------------------------------------------------
# Required: reductions/exits are never gated
# ---------------------------------------------------------------------------

def test_exit_never_gated_by_horizon(tmp_path) -> None:
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=0.0,
        min_weight=0.0,
        max_weight=0.0,
        expected_return=None,
        as_of=NOW - timedelta(days=30),  # stale, irrelevant for an exit
        # no horizon_days at all
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(),
        positions=[
            FakeBrokerPosition(
                symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0
            )
        ],
    )

    intent = _buy(executor, matrix)

    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is True


def test_reduction_below_zero_target_never_gated(tmp_path) -> None:
    # Held 0.20 vs a 0.05 target: a partial de-risk, no horizon metadata needed.
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=0.05,
        min_weight=0.0,
        max_weight=0.10,
        expected_return=float("nan"),
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(),
        positions=[
            FakeBrokerPosition(
                symbol="AAA", qty=2.0, market_value=200.0, avg_entry_price=100.0
            )
        ],
    )

    intent = _buy(executor, matrix)

    assert intent is not None and intent.side == "sell"


def test_short_cover_is_a_reduction_not_an_entry(tmp_path) -> None:
    # current weight -0.10 -> target 0.0 is a BUY that reduces exposure, so the
    # entry gate (horizon/as_of/edge) must not apply.
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=0.0,
        min_weight=0.0,
        max_weight=0.0,
        expected_return=None,
        as_of=NOW - timedelta(days=30),
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(),
        positions=[
            FakeBrokerPosition(
                symbol="AAA", qty=-1.0, market_value=-100.0, avg_entry_price=100.0
            )
        ],
    )

    intent = _buy(executor, matrix)

    assert intent is not None
    assert intent.side == "buy"
    assert intent.reduce_only is True


# ---------------------------------------------------------------------------
# Required: short-side entries/increases are gated too (SPEC-W1-08)
# ---------------------------------------------------------------------------

def test_opening_a_short_is_gated_by_the_horizon_edge_gate(tmp_path, capsys) -> None:
    # Reviewer gap: `is_entry` only looked at delta > 0, so opening a short from
    # flat bypassed the whole horizon/as_of/edge contract.
    matrix = _alloc({"AAA": _target(target_weight=-0.10, expected_return=0.0005)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    intent = _buy(executor, matrix)

    assert intent is None
    out = capsys.readouterr().out
    assert "skip entry AAA" in out
    assert "direction=short" in out
    # +5bps for a long is -5bps of edge for a short: refused either way.
    assert "expected_edge_bps=-5.0" in out


def test_short_entry_rejected_when_the_model_expects_a_rise(tmp_path, capsys) -> None:
    # +500bps for a LONG is -500bps of edge for a SHORT: a short may never be
    # justified by a bullish expected return.
    matrix = _alloc({"AAA": _target(target_weight=-0.10, expected_return=0.05)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    assert _buy(executor, matrix) is None
    out = capsys.readouterr().out
    assert "expected_edge_bps=-500.0" in out
    assert "direction=short" in out


def test_short_entry_allowed_when_the_directional_edge_clears_the_hurdle(
    tmp_path, capsys
) -> None:
    # -5% expected return => +500bps of SHORT edge: the entry is allowed.
    matrix = _alloc({"AAA": _target(target_weight=-0.10, expected_return=-0.05)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store())

    intent = _buy(executor, matrix)

    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is False
    out = capsys.readouterr().out
    assert "edge gate PASS AAA" in out
    assert "expected_edge_bps=500.0" in out
    assert "direction=short" in out


def test_increasing_an_existing_short_is_gated(tmp_path, capsys) -> None:
    # Held short -0.10, target -0.20: an exposure INCREASE, so gated.
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=-0.20,
        min_weight=-0.25,
        max_weight=-0.15,
        expected_return=0.0005,  # 5bps, below the 20bps hurdle for any direction
        as_of=NOW,
        horizon_days=1,
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(),
        positions=[
            FakeBrokerPosition(
                symbol="AAA", qty=-1.0, market_value=-100.0, avg_entry_price=100.0
            )
        ],
    )

    assert _buy(executor, matrix) is None
    assert "direction=short" in capsys.readouterr().out


def test_flipping_long_to_short_is_gated_and_reduces_to_flat(tmp_path, capsys) -> None:
    # +0.05 -> -0.05 crosses zero: exposure rises again, so it is an entry. The
    # entry is refused (``expected_return`` absent), and the old LONG must not be
    # left open: the reduction leg still takes it to 0.0 as an ungated,
    # reduce-only MARKET order (SPEC-W2-04 I4).
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=-0.05,
        min_weight=-0.10,
        max_weight=0.0,
        expected_return=None,
        as_of=NOW,
        horizon_days=1,
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(),
        positions=[
            # A $5 long == one MAX_POSITION_SIZE order, so the de-risking leg is
            # not also truncated by the per-order notional guardrail.
            FakeBrokerPosition(
                symbol="AAA", qty=0.05, market_value=5.0, avg_entry_price=100.0
            )
        ],
    )

    intent = _buy(executor, matrix)
    out = capsys.readouterr().out
    # The SHORT entry itself was refused ...
    assert "skip entry AAA" in out
    assert "side flip refused by entry gates" in out
    # ... but the position is taken flat, ungated and as a market order.
    assert intent is not None
    assert intent.side == "sell"
    assert intent.reduce_only is True
    assert intent.order_style == "market"
    assert intent.target_weight_after == pytest.approx(0.0, abs=1e-9)


def test_partial_short_reduction_stays_exempt(tmp_path) -> None:
    # -0.20 -> -0.10 shrinks exposure: a reduction, never gated.
    row = SimpleNamespace(
        symbol="AAA",
        target_weight=-0.10,
        min_weight=-0.15,
        max_weight=-0.05,
        expected_return=float("nan"),
        as_of=NOW - timedelta(days=30),
    )
    matrix = _alloc({"AAA": row})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(),
        positions=[
            FakeBrokerPosition(
                symbol="AAA", qty=-2.0, market_value=-200.0, avg_entry_price=100.0
            )
        ],
    )

    intent = _buy(executor, matrix)

    assert intent is not None
    assert intent.side == "buy"
    assert intent.reduce_only is True


# ---------------------------------------------------------------------------
# Price freshness + source telemetry (invariant I4)
# ---------------------------------------------------------------------------

def test_fresh_intraday_price_is_preferred_and_reported(tmp_path) -> None:
    records = [
        PointInTimeRecord(
            event_time=NOW - timedelta(hours=20),
            available_at=NOW - timedelta(hours=20),
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=42.0,
            revision_id="daily",
        )
    ]
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store(price=101.0, records=records)
    )

    intent = _buy(executor, matrix)

    assert intent is not None
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price_source"] == "intraday_close"
    assert telemetry["price"] == pytest.approx(101.0)
    assert telemetry["price_age_seconds"] == pytest.approx(0.0)
    # Sized off the intraday close, never yesterday's 42.0. SPEC-W2-04 I2: the
    # quantity is clamped against the LIMIT the order may pay (a marketable
    # limit sits above the reference price), so the notional can never exceed
    # MAX_POSITION_SIZE at the venue.
    entry_notional = min(0.10 * 1000.0, config.MAX_POSITION_SIZE)
    assert intent.quantity == pytest.approx(
        clamp_position_size(entry_notional, intent.limit_price), abs=1e-6
    )
    assert intent.quantity * intent.limit_price <= config.MAX_POSITION_SIZE + 1e-9
    assert intent.quantity != clamp_position_size(entry_notional, 42.0)


def test_daily_close_fallback_used_when_intraday_price_missing(tmp_path) -> None:
    available_at = NOW - timedelta(minutes=5)
    records = [
        PointInTimeRecord(
            event_time=available_at,
            available_at=available_at,
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=98.5,
            revision_id="daily",
        )
    ]
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        # The intraday close is broken, but the venue still reports a real
        # book: the executor must fall back to the DAILY close for the PRICE.
        _Store(price=float("nan"), quote_price=98.5, records=records),
    )

    intent = _buy(executor, matrix)

    assert intent is not None
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price_source"] == "daily_close"
    assert telemetry["price"] == pytest.approx(98.5)
    assert telemetry["price_age_seconds"] == pytest.approx(300.0)
    assert telemetry["stale"] is False
    entry_notional = min(0.10 * 1000.0, config.MAX_POSITION_SIZE)
    assert intent.quantity == pytest.approx(
        clamp_position_size(entry_notional, intent.limit_price), abs=1e-6
    )
    assert intent.quantity * intent.limit_price <= config.MAX_POSITION_SIZE + 1e-9


def test_stale_daily_close_fallback_is_rejected(tmp_path, capsys) -> None:
    available_at = NOW - timedelta(seconds=2 * config.MAX_DATA_STALENESS_SECONDS)
    records = [
        PointInTimeRecord(
            event_time=available_at,
            available_at=available_at,
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=98.5,
            revision_id="daily",
        )
    ]
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price=float("nan"), records=records),
    )

    intent = _buy(executor, matrix)

    assert intent is None
    out = capsys.readouterr().out
    assert "stale_price" in out
    assert "price_source=daily_close" in out
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["stale"] is True
    assert telemetry["price_source"] == "daily_close"


def test_future_daily_close_is_never_used(tmp_path) -> None:
    available_at = NOW + timedelta(minutes=5)  # not knowable yet
    records = [
        PointInTimeRecord(
            event_time=available_at,
            available_at=available_at,
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=98.5,
            revision_id="daily",
        )
    ]
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price=float("nan"), records=records),
    )

    assert _buy(executor, matrix) is None
    assert executor._last_price_telemetry["AAA"]["price"] is None


def test_no_price_at_all_is_reported_as_stale(tmp_path, capsys) -> None:
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path, _TelemetryBroker(equity=1000.0), matrix, _Store(price=float("nan"))
    )

    assert _buy(executor, matrix) is None
    out = capsys.readouterr().out
    assert "stale_price" in out
    assert "price_age_seconds=unknown" in out


def test_intraday_price_age_reported_by_store_is_enforced(tmp_path, capsys) -> None:
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price=100.0, price_age_seconds=config.MAX_DATA_STALENESS_SECONDS + 1.0),
    )

    assert _buy(executor, matrix) is None
    assert f"price_age_seconds={config.MAX_DATA_STALENESS_SECONDS + 1}" in capsys.readouterr().out


def test_intraday_price_age_from_available_at(tmp_path) -> None:
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price_age_seconds=None, price_available_at=NOW - timedelta(seconds=120)),
    )

    assert _buy(executor, matrix) is not None
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price_age_seconds"] == pytest.approx(120.0)


def test_intraday_price_available_at_provenance_is_used(tmp_path) -> None:
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price_age_seconds=None, price_available_at=NOW - timedelta(seconds=120)),
    )

    assert _buy(executor, matrix) is not None
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price_age_seconds"] == pytest.approx(120.0)


def test_unknown_intraday_price_age_is_rejected_as_stale(tmp_path, capsys) -> None:
    # Reviewer gap: a price with NO timestamped provenance was assumed 0s old
    # ("fresher than fresh"). Unknown age must fail closed as `stale_price`.
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price=100.0, price_age_seconds=None),  # no age, no records
    )

    assert _buy(executor, matrix) is None

    out = capsys.readouterr().out
    assert "stale_price" in out
    assert "price_age_seconds=unknown" in out
    assert "price_source=intraday_close" in out
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price"] == pytest.approx(100.0)
    assert telemetry["price_age_seconds"] is None
    assert telemetry["stale"] is True


def test_intraday_price_age_falls_back_to_store_provenance(tmp_path) -> None:
    # The row carries no age, but the store has a timestamped close record for
    # the symbol: that record's `available_at` is the price's provenance.
    available_at = NOW - timedelta(seconds=90)
    records = [
        PointInTimeRecord(
            event_time=available_at,
            available_at=available_at,
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=100.0,
            revision_id="AAA:bar",
        )
    ]
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price=100.0, price_age_seconds=None, records=records),
    )

    assert _buy(executor, matrix) is not None
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price_source"] == "intraday_close"
    assert telemetry["price_age_seconds"] == pytest.approx(90.0)
    assert telemetry["stale"] is False


def test_non_finite_intraday_price_falls_back_to_daily(tmp_path) -> None:
    available_at = NOW - timedelta(seconds=30)
    records = [
        PointInTimeRecord(
            event_time=available_at,
            available_at=available_at,
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=77.0,
            revision_id="daily",
        )
    ]
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price=math.inf, quote_price=98.5, records=records),
    )

    assert _buy(executor, matrix) is not None
    assert executor._last_price_telemetry["AAA"]["price"] == pytest.approx(77.0)


# ---------------------------------------------------------------------------
# SPEC-W1-08 I4 (F1): a REAL store priced off daily closes must say so
#
# ``PointInTimeFeatureStore.build_intraday_snapshot`` falls back to the daily
# resolution when the store holds no hourly bars (first run / ingest failure).
# That price is finite -- so the executor used to label it ``intraday_close`` --
# but it is a DAILY close, and an operator/overnight risk review must see that.
# The freshness gate applies to it exactly like any other price.
# ---------------------------------------------------------------------------


def _real_daily_close_store(
    *, symbol: str = "AAA", available_at: datetime, price: float = 98.5
) -> PointInTimeFeatureStore:
    """A real store holding ONE daily close plus its contemporaneous quote.

    The daily close proves the W1-08 price-freshness path; the bid/ask records
    are what the SPEC-W2-04 hurdle needs to price a real round trip (a close is
    a PRICE, not a quote -- without a book the entry is refused).
    """
    store = PointInTimeFeatureStore(":mem:")
    records = [
        PointInTimeRecord(
            event_time=available_at,
            available_at=available_at,
            source="alpaca",
            entity_id=symbol,
            field="close",
            value=price,
            # No 'T' in the revision id == a DAILY close (not an hourly bar).
            revision_id=available_at.date().isoformat(),
        )
    ]
    for field, value in (
        ("bid", round(price * 0.99975, 4)),
        ("ask", round(price * 1.00025, 4)),
    ):
        records.append(
            PointInTimeRecord(
                event_time=available_at,
                available_at=available_at,
                source="alpaca",
                entity_id=symbol,
                field=field,
                value=value,
                revision_id=f"quote-{available_at.isoformat()}",
            )
        )
    assert store.upsert_records(records) == 3
    return store


def test_real_store_fresh_daily_close_order_reports_daily_close(tmp_path) -> None:
    available_at = NOW - timedelta(minutes=5)
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _real_daily_close_store(available_at=available_at),
    )

    intent = _buy(executor, matrix)

    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price_source"] == "daily_close"
    assert telemetry["price"] == pytest.approx(98.5)
    assert telemetry["price_age_seconds"] == pytest.approx(300.0)
    assert telemetry["stale"] is False
    assert intent is not None and intent.side == "buy"
    entry_notional = min(0.10 * 1000.0, config.MAX_POSITION_SIZE)
    assert intent.quantity == pytest.approx(
        clamp_position_size(entry_notional, intent.limit_price), abs=1e-6
    )
    assert intent.quantity * intent.limit_price <= config.MAX_POSITION_SIZE + 1e-9


def test_real_store_stale_daily_close_order_is_rejected(tmp_path, capsys) -> None:
    available_at = NOW - timedelta(seconds=2 * config.MAX_DATA_STALENESS_SECONDS)
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _real_daily_close_store(available_at=available_at),
    )

    intent = _buy(executor, matrix)

    assert intent is None
    out = capsys.readouterr().out
    assert "stale_price" in out
    assert "price_source=daily_close" in out
    telemetry = executor._last_price_telemetry["AAA"]
    assert telemetry["price_source"] == "daily_close"
    assert telemetry["price_age_seconds"] == pytest.approx(
        2 * config.MAX_DATA_STALENESS_SECONDS
    )
    assert telemetry["stale"] is True


def test_lineage_daily_close_marker_alone_sets_the_source(tmp_path) -> None:
    # A snapshot without the ``last_price_is_daily`` column (older/duck-typed
    # producer) still proves provenance via ``lineage['price_sources']``.
    available_at = NOW - timedelta(minutes=2)
    records = [
        PointInTimeRecord(
            event_time=available_at,
            available_at=available_at,
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=98.5,
            revision_id="daily",
        )
    ]
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(
            price=98.5,
            price_age_seconds=120.0,
            records=records,
            lineage={"price_sources": {"AAA": "daily_close"}},
        ),
    )

    assert _buy(executor, matrix) is not None
    assert executor._last_price_telemetry["AAA"]["price_source"] == "daily_close"


# ---------------------------------------------------------------------------
# Missing quote spread must never look like a zero spread (SPEC-W1-08)
# ---------------------------------------------------------------------------

def _signal(**features) -> object:
    return compute_tactical_signal(
        symbol="AAA", intraday_features=pd.Series(dict(features))
    )


def test_missing_quote_spread_is_penalized_not_free() -> None:
    # The store fills NaN features with 0.0 and flags them via `*_missing`, so
    # trusting `spread_bps == 0.0` would make an untradeable quote look free.
    # With the maximal spread penalty the (otherwise neutral) timing score stays
    # below the entry threshold and the signal is a hold, not a buy.
    signal = _signal(
        last_price=100.0,
        spread_bps=0.0,
        spread_bps_missing=1.0,
        vwap_distance=0.0,
        order_flow_imbalance=0.0,
        volume_percentile=0.5,
    )
    assert signal.action == "hold"


def test_reported_tight_spread_still_produces_a_timing_signal() -> None:
    # Control case: a genuinely reported tight quote keeps the normal behavior.
    signal = _signal(
        last_price=100.0,
        spread_bps=5.0,
        spread_bps_missing=0.0,
        vwap_distance=0.0,
        order_flow_imbalance=0.0,
        volume_percentile=0.5,
    )
    assert signal.action == "buy"


def test_missing_quote_spread_falls_back_to_bar_range_as_proxy() -> None:
    # No quotes, but the bar range is a conservative spread proxy: a 500bps bar
    # range is far above MAX_SPREAD_BPS, so the executor refuses to time an order.
    signal = _signal(
        last_price=100.0,
        spread_bps=0.0,
        spread_bps_missing=1.0,
        bar_range_bps=500.0,
        bar_range_bps_missing=0.0,
        vwap_distance=0.0,
        order_flow_imbalance=0.0,
        volume_percentile=0.5,
    )
    assert signal.action == "hold"
    assert signal.reason == "spread too wide"


def test_unreported_bar_range_keeps_the_maximal_spread_penalty() -> None:
    # Neither quotes nor a bar range are known => max penalty, never 0.0.
    signal = _signal(
        last_price=100.0,
        spread_bps=0.0,
        spread_bps_missing=1.0,
        bar_range_bps=0.0,
        bar_range_bps_missing=1.0,
        vwap_distance=0.0,
        order_flow_imbalance=0.0,
        volume_percentile=0.5,
    )
    assert signal.action == "hold"


def test_missing_quote_spread_blocks_the_order_end_to_end(tmp_path) -> None:
    # The end-to-end consequence: a vendor that reports no quotes but a 500bps
    # bar range (a wide, expensive bar) must not produce an order. The position
    # is held INSIDE its envelope so the out-of-envelope urgency override does
    # not apply: this is the timing-edge path only.
    class _NoQuoteStore(_Store):
        def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
            snapshot = super().build_intraday_snapshot(
                symbols=symbols, as_of=as_of, lookback_minutes=lookback_minutes
            )
            snapshot.frame["spread_bps"] = 0.0  # what the store's NaN fill does
            snapshot.frame["spread_bps_missing"] = 1.0
            snapshot.frame["bar_range_bps"] = 500.0
            snapshot.frame["bar_range_bps_missing"] = 0.0
            return snapshot

    matrix = _alloc({"AAA": _target()})  # target 0.10, envelope [0.075, 0.125]
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _NoQuoteStore(),
        positions=[
            # 0.078 weight: still inside the envelope, so a 0.022 addition would
            # be sized by the timing signal (urgency 0 => no order).
            FakeBrokerPosition(
                symbol="AAA", qty=0.78, market_value=78.0, avg_entry_price=100.0
            )
        ],
    )

    assert _buy(executor, matrix) is None


def test_intraday_price_age_negative_is_clamped_to_zero(tmp_path) -> None:
    # Clock skew: a bar stamped slightly in the future is 0s old, never negative.
    matrix = _alloc({"AAA": _target()})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price_age_seconds=-30.0),
    )

    assert _buy(executor, matrix) is not None
    assert executor._last_price_telemetry["AAA"]["price_age_seconds"] == pytest.approx(0.0)


def test_stale_price_blocks_a_reduction_too(tmp_path) -> None:
    # An order is never priced off a stale close -- not even a de-risking one.
    matrix = _alloc({"AAA": _target(target_weight=0.0)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1000.0),
        matrix,
        _Store(price=100.0, price_age_seconds=config.MAX_DATA_STALENESS_SECONDS + 5.0),
        positions=[
            FakeBrokerPosition(
                symbol="AAA", qty=1.0, market_value=100.0, avg_entry_price=100.0
            )
        ],
    )

    assert _buy(executor, matrix) is None
