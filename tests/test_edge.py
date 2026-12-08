"""SPEC-W2-04 -- all-in net-edge hurdle + passive/marketable limit orders.

Every test here is about a decision that would have passed the old static
``all_in_cost + max(MIN_TRADE_EDGE_BPS, OPPORTUNITY_CARRY_BPS_DAY * days)``
hurdle but must not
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

import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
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
from src.replay import CostModel, _execute_fill
from src.tactical_executor import (
    TacticalSignal,
    convert_weight_delta_to_order_intent,
    quote_for_edge,
)
from tests.test_horizon_edge_gate import (
    NOW,
    _Store,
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
        # These cases exercise other invariants on a KNOWN-fresh quote. The
        # age is stated explicitly because omitting it now fails closed
        # (``stale_quote``, SPEC-W2-04 I3).
        quote_age_seconds=0.0,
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


def test_omitted_quote_age_fails_closed() -> None:
    """I3: an OMITTED quote age is unknown age, never a fresh 0s.

    The same book that passes with ``quote_age_seconds=0.0`` must be refused
    when the caller simply forgets to say how old the quote is. A default of
    ``0.0`` made every forgotten argument silently free; the default is now
    ``None`` and it names ``stale_quote``.
    """
    fresh = _edge()
    assert fresh.allowed is True and "stale_quote" not in fresh.reasons

    omitted = evaluate_net_edge(
        expected_return=0.0050,
        horizon_days=1,
        reference_price=MID,
        bid=BID,
        ask=ASK,
        atr_bps=None,
        urgency=0.2,
        symbol="AAA",
    )

    assert omitted.allowed is False
    assert "stale_quote" in omitted.reasons
    # The failure is honest about costs: a stale price is not a cheap one.
    assert omitted.all_in_cost_bps == pytest.approx(fresh.all_in_cost_bps)
    # An explicitly unknown age behaves exactly like the omitted argument.
    assert _edge(quote_age_seconds=None).allowed is False
    assert _edge(quote_age_seconds=float("nan")).allowed is False


def test_entry_gates_default_price_age_fails_closed(tmp_path) -> None:
    """``_entry_gates_pass`` must not assume an unstated price OR quote age."""
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})  # 500 bps
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1_000.0), matrix, _Store())
    # A REAL book, so the only thing under test is the AGE evidence.
    fresh_book = {"last_price": 100.0, "bid": BID, "ask": ASK}

    allowed_without_age = executor._entry_gates_pass(
        symbol="AAA",
        target=_target(expected_return=0.05, horizon_days=1),
        allocation=matrix,
        now=NOW,
        desired_delta_weight=0.10,
        features=dict(fresh_book),
        last_price=100.0,
        urgency=0.2,
    )

    assert allowed_without_age is False
    assert executor._last_edge_breakdown["AAA"].allowed is False
    assert "stale_quote" in executor._last_edge_breakdown["AAA"].reasons

    # A stated PRICE age alone is still not enough: without the quote's own age
    # the book is unprovable, so the decision stays refused.
    allowed_price_age_only = executor._entry_gates_pass(
        symbol="AAA",
        target=_target(expected_return=0.05, horizon_days=1),
        allocation=matrix,
        now=NOW,
        desired_delta_weight=0.10,
        features=dict(fresh_book),
        last_price=100.0,
        price_age_seconds=0.0,
        urgency=0.2,
    )
    assert allowed_price_age_only is False
    assert "stale_quote" in executor._last_edge_breakdown["AAA"].reasons

    # BOTH stated fresh ages are what make the very same decision passable.
    allowed_with_age = executor._entry_gates_pass(
        symbol="AAA",
        target=_target(expected_return=0.05, horizon_days=1),
        allocation=matrix,
        now=NOW,
        desired_delta_weight=0.10,
        features={**fresh_book, "quote_age_seconds": 0.0},
        last_price=100.0,
        price_age_seconds=0.0,
        urgency=0.2,
    )

    assert allowed_with_age is True


def test_quote_age_requires_explicit_evidence() -> None:
    """I3: the quote's OWN age is required; a price age is never a substitute.

    ``quote_age_seconds`` is the only acceptable evidence of book freshness:
    missing / NaN / flagged-missing ages are UNKNOWN (-> ``stale_quote``), and a
    fresh bar close cannot launder an older book. Future-dated stamps keep their
    negative age so the staleness check fails closed.
    """
    from src.tactical_executor import _effective_quote_age_seconds

    book = {"bid": BID, "ask": ASK, "quote_age_seconds": 0.0}

    assert _effective_quote_age_seconds(book, 0.0) == pytest.approx(0.0)
    # The OLDER of the two ages is charged.
    assert _effective_quote_age_seconds(
        {**book, "quote_age_seconds": 30.0}, 5.0
    ) == pytest.approx(30.0)
    assert _effective_quote_age_seconds(
        {**book, "quote_age_seconds": 5.0}, 30.0
    ) == pytest.approx(30.0)

    # No fallback to the price age, ever.
    assert _effective_quote_age_seconds({"bid": BID, "ask": ASK}, 0.0) is None
    assert (
        _effective_quote_age_seconds(
            {**book, "quote_age_seconds": float("nan")}, 0.0
        )
        is None
    )
    assert (
        _effective_quote_age_seconds({**book, "quote_age_seconds_missing": 1.0}, 0.0)
        is None
    )

    # An unknown PRICE age stays unknown, whatever the quote age is.
    assert _effective_quote_age_seconds(book, None) is None

    # Future-dated (negative) stamps fail closed.
    assert _effective_quote_age_seconds(
        {**book, "quote_age_seconds": -30.0}, 0.0
    ) == pytest.approx(-30.0)
    assert _effective_quote_age_seconds(book, -5.0) == pytest.approx(-5.0)

    # 0A-6 / I3: a PRESENT but malformed stamp is unprovable evidence. A stated
    # 0.0 age must not launder it into the freshest possible book.
    for bad in ("invalid", datetime(2026, 1, 5, 15, 0), 12_345):
        assert (
            _effective_quote_age_seconds({**book, "quote_timestamp": bad}, 0.0)
            is None
        ), bad
        assert (
            _effective_quote_age_seconds({**book, "timestamp": bad}, 0.0) is None
        ), bad
    # The SAME feature row with a parseable aware stamp stays fresh when the
    # decision clock is supplied (0A-7: a stamp is now AGED against the clock).
    assert _effective_quote_age_seconds(
        {**book, "quote_timestamp": "2026-01-05T15:00:00+00:00"},
        0.0,
        now=datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc),
    ) == pytest.approx(0.0)
    # ... and without a clock the stamp cannot be verified, so it fails closed.
    assert (
        _effective_quote_age_seconds(
            {**book, "quote_timestamp": "2026-01-05T15:00:00+00:00"}, 0.0
        )
        is None
    )


def test_a_quote_timestamp_is_charged_alongside_the_stated_age() -> None:
    """I3 (0A-7): a timestamp and a stated age are TWO legs, not a choice.

    ``quote_age_seconds=0.0`` next to an ancient stamp is a CONTRADICTION, not a
    fresh book: the stamp's own age (~8e8 s for ``2000-01-01``) must be charged
    so the entry is refused as ``stale_quote``. A future-dated stamp keeps its
    negative age (never clamped to ``0.0``) and a stamp that cannot be verified
    against the decision clock fails closed.
    """
    from src.tactical_executor import _effective_quote_age_seconds

    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    book = {"bid": BID, "ask": ASK, "quote_age_seconds": 0.0}

    ancient = _effective_quote_age_seconds(
        {**book, "quote_timestamp": "2000-01-01T00:00:00+00:00"}, 0.0, now=now
    )
    assert ancient is not None
    assert ancient > float(config.MAX_DATA_STALENESS_SECONDS)
    assert ancient == pytest.approx(
        (now - datetime(2000, 1, 1, tzinfo=timezone.utc)).total_seconds()
    )

    future = _effective_quote_age_seconds(
        {**book, "quote_timestamp": "2100-01-01T00:00:00+00:00"}, 0.0, now=now
    )
    assert future is not None and future < 0.0

    # A stamp consistent with the decision clock stays fresh.
    assert _effective_quote_age_seconds(
        {**book, "quote_timestamp": now.isoformat()}, 0.0, now=now
    ) == pytest.approx(0.0)
    # Every accepted spelling is checked, not just ``quote_timestamp``.
    for name in ("quote_as_of", "quote_ts", "timestamp", "as_of", "ts"):
        aged = _effective_quote_age_seconds(
            {**book, name: "2000-01-01T00:00:00+00:00"}, 0.0, now=now
        )
        assert aged is not None and aged > float(config.MAX_DATA_STALENESS_SECONDS), name

    # Without a decision clock the stamp cannot be aged -> unprovable (None).
    assert (
        _effective_quote_age_seconds(
            {**book, "quote_timestamp": "2000-01-01T00:00:00+00:00"}, 0.0
        )
        is None
    )


def test_entry_gates_reject_a_contradictory_quote_timestamp(tmp_path) -> None:
    """I3 (0A-7) end-to-end: an ancient/future stamp refuses the ENTRY.

    The row claims a 0-second-old book while carrying a 26-year-old (or a
    future-dated) timestamp. ``_entry_gates_pass`` must age the row against its
    decision clock and publish ``allowed=False`` with ``stale_quote`` -- the
    stated age can neither hide nor rescue the stamp.
    """
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path, _TelemetryBroker(equity=1_000.0), matrix, _Store()
    )
    book = {
        "last_price": 100.0,
        "bid": BID,
        "ask": ASK,
        "quote_age_seconds": 0.0,
    }

    def _gates(stamp: datetime) -> bool:
        return executor._entry_gates_pass(
            symbol="AAA",
            target=_target(expected_return=0.05, horizon_days=1),
            allocation=matrix,
            now=NOW,
            desired_delta_weight=0.10,
            features={**book, "quote_timestamp": stamp},
            last_price=100.0,
            price_age_seconds=0.0,
            urgency=0.2,
        )

    # Control: a stamp at the decision clock is a genuinely fresh book.
    assert _gates(NOW) is True
    assert executor._last_edge_breakdown["AAA"].allowed is True

    # An ANCIENT stamp (2000-01-01) paired with a 0.0 stated age is refused.
    assert _gates(datetime(2000, 1, 1, tzinfo=timezone.utc)) is False
    stored = executor._last_edge_breakdown["AAA"]
    assert stored.allowed is False
    assert "stale_quote" in stored.reasons
    assert stored.quote_age_seconds > float(config.MAX_DATA_STALENESS_SECONDS)

    # A FUTURE stamp (2100-01-01) is negative -> refused, never clamped.
    assert _gates(datetime(2100, 1, 1, tzinfo=timezone.utc)) is False
    stored = executor._last_edge_breakdown["AAA"]
    assert stored.allowed is False
    assert "stale_quote" in stored.reasons
    assert stored.quote_age_seconds < 0.0


@pytest.mark.parametrize(
    "bad_age",
    [float("nan"), float("inf"), float("-inf"), "invalid", None, True],
)
def test_a_non_finite_price_age_can_never_look_fresh(tmp_path, bad_age) -> None:
    """I3 / F3 (0A-9): an unprovable PRICE age never launders a fresh book.

    ``_effective_quote_age_seconds`` collected the price age into ``ages`` and
    folded it with ``max()``. ``max([0.0, float('nan')])`` is ``0.0`` in Python,
    so a ``NaN`` price age next to a flattering ``quote_age_seconds=0.0``
    produced a 0-second-old book and ``_entry_gates_pass`` returned ``True``;
    ``"invalid"`` raised ``ValueError`` out of the gate. A non-finite /
    non-numeric age is UNPROVABLE, so it must resolve to an unknown age (never
    an exception, never a silent ``0.0``) and the entry must be refused as
    ``stale_quote``.
    """
    from src.tactical_executor import _effective_quote_age_seconds

    book = {"bid": BID, "ask": ASK, "quote_age_seconds": 0.0}

    # The age helper never raises and never returns a finite 0.0 for it.
    effective = _effective_quote_age_seconds(book, bad_age)
    assert effective is None or (
        isinstance(effective, float) and effective < 0.0
    ), f"{bad_age!r} produced a fresh quote age {effective!r}"

    # ... and the ENTRY GATE refuses it with a published verdict.
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path, _TelemetryBroker(equity=1_000.0), matrix, _Store()
    )
    allowed = executor._entry_gates_pass(
        symbol="AAA",
        target=_target(expected_return=0.05, horizon_days=1),
        allocation=matrix,
        now=NOW,
        desired_delta_weight=0.10,
        features={**book, "last_price": 100.0},
        last_price=100.0,
        price_age_seconds=bad_age,
        urgency=0.2,
    )
    assert allowed is False, f"{bad_age!r} let the entry through"
    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "stale_quote" in breakdown.reasons


def test_early_refusals_still_record_and_log_an_edge_breakdown(
    tmp_path, capsys
) -> None:
    """I5: EVERY entry decision publishes a ``Breakdown`` -- even one refused
    before the hurdle (rate guard, invalid horizon, missing/stale as_of).

    Each refusal must appear BOTH in ``self._last_edge_breakdown[symbol]`` (so
    later analysis can read the verdict) and in the log as
    ``breakdown_json=<full precision payload>`` with ``allowed=false``.
    """
    import json

    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1_000.0), matrix, _Store())
    fresh_book = {
        "last_price": 100.0,
        "bid": BID,
        "ask": ASK,
        "quote_age_seconds": 0.0,
    }

    def _run(target, allocation=matrix) -> bool:
        return executor._entry_gates_pass(
            symbol="AAA",
            target=target,
            allocation=allocation,
            now=NOW,
            desired_delta_weight=0.10,
            features=dict(fresh_book),
            last_price=100.0,
            price_age_seconds=0.0,
            urgency=0.2,
        )

    def _target_row(**overrides):
        row = {
            "expected_return": 0.05,
            "horizon_days": 1,
            "as_of": NOW,
            "guard_reason": None,
        }
        row.update(overrides)
        return SimpleNamespace(**row)

    cases = [
        (
            _target_row(guard_reason="rate_guard:stale"),
            matrix,
            "rate_guard:stale",
        ),
        (_target_row(horizon_days=0), matrix, "invalid_horizon"),
        (
            _target_row(as_of=None),
            SimpleNamespace(as_of=None),
            "missing_allocation_as_of",
        ),
        (
            _target_row(as_of=NOW - timedelta(days=30)),
            matrix,
            "stale_allocation_as_of",
        ),
    ]

    for target, allocation, expected_reason in cases:
        capsys.readouterr()
        executor._last_edge_breakdown.pop("AAA", None)

        assert _run(target, allocation) is False

        breakdown = executor._last_edge_breakdown["AAA"]
        assert breakdown.allowed is False
        assert expected_reason in breakdown.reasons
        # The market diagnostics survive alongside the early refusal reason.
        assert breakdown.quote_age_seconds == pytest.approx(0.0)

        out = capsys.readouterr().out
        assert "[executor] edge breakdown AAA:" in out
        assert "breakdown_json=" in out
        payload = out.split("breakdown_json=", 1)[1].splitlines()[0]
        logged = json.loads(payload)
        assert logged["allowed"] is False
        assert expected_reason in logged["reasons"]


def test_post_gate_entry_refusals_overwrite_the_breakdown(tmp_path, capsys) -> None:
    """I5 (0A-8): a refusal AFTER the gates must not leave ``allowed=True``.

    ``_entry_gates_pass`` publishes an ``allowed=True`` verdict, and the entry is
    then still refused downstream (turnover cooldown, portfolio-manager
    rejection). Those refusals used to be a bare ``return None``: the stored
    breakdown and the last logged ``breakdown_json=`` claimed an entry that never
    existed, and named no cause. Each must overwrite the stored verdict with
    ``allowed=False`` plus its own reason and re-log the payload.
    """
    import json

    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})

    def _logged_reasons(captured: str) -> dict:
        logged = json.loads(captured.rsplit("breakdown_json=", 1)[1].splitlines()[0])
        return logged

    # (a) Cash-account turnover cooldown: a recent increase for this symbol.
    broker = _TelemetryBroker(equity=1_000.0)
    broker.is_cash_account = lambda: True  # cash account exercises turnover damping
    broker.set_positions([])
    executor, _, _ = _executor(tmp_path, broker, matrix, _Store())
    executor._last_increase_ts["AAA"] = NOW  # noqa: SLF001

    assert _buy(executor, matrix) is None
    assert broker.submitted == []
    stored = executor._last_edge_breakdown["AAA"]
    assert stored.allowed is False
    assert "turnover_cooldown" in stored.reasons
    logged = _logged_reasons(capsys.readouterr().out)
    assert logged["allowed"] is False
    assert "turnover_cooldown" in logged["reasons"]

    # (b) The portfolio manager refuses the intent (no settled cash).
    second = tmp_path / "second"
    second.mkdir()
    cashless = _TelemetryBroker(equity=1_000.0, cash=0.0)
    cashless.set_positions([])
    pm_executor, _, _ = _executor(second, cashless, matrix, _Store())

    assert _buy(pm_executor, matrix) is None
    assert cashless.submitted == []
    stored = pm_executor._last_edge_breakdown["AAA"]
    assert stored.allowed is False
    assert "portfolio_manager_rejected" in stored.reasons
    logged = _logged_reasons(capsys.readouterr().out)
    assert logged["allowed"] is False
    assert "portfolio_manager_rejected" in logged["reasons"]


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


def test_executor_refuses_a_spread_bps_only_snapshot(tmp_path, capsys) -> None:
    """A snapshot with ``spread_bps`` alone is refused as ``missing_quote``.

    The store's ``spread_bps`` is a summary statistic, not a book: it carries no
    executable bid/ask and no quote age, so an entry priced from it would be
    priced from nothing (SPEC-W2-04 I3).
    """

    class _SpreadOnlyStore(_Store):
        def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
            from src.data import FeatureSnapshot

            snapshot = super().build_intraday_snapshot(
                symbols=symbols, as_of=as_of, lookback_minutes=lookback_minutes
            )
            frame = snapshot.frame.drop(columns=["bid", "ask", "quote_age_seconds"])
            frame["spread_bps"] = 5.0
            frame["spread_bps_missing"] = 0.0
            return FeatureSnapshot(
                frame=frame,
                as_of=snapshot.as_of,
                horizon=snapshot.horizon,
                lineage=dict(snapshot.lineage),
            )

    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1_000.0),
        matrix,
        _SpreadOnlyStore(),
    )

    assert _buy(executor, matrix) is None
    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "missing_quote" in breakdown.reasons
    assert breakdown.limit_price_buy is None
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "missing_quote"
    assert "quote_source=missing_quote" in capsys.readouterr().out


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
    # SPEC-W7-01 item 7: the all-in cost (14 bps here) is paid once, plus
    # max(MIN_TRADE_EDGE_BPS=15, OPPORTUNITY_CARRY_BPS_DAY*4=6) = 15 bps,
    # so the required edge is 29 bps over 4 days.
    breakdown = _edge(expected_return=0.0028, horizon_days=4)

    assert breakdown.allowed is False
    assert "below_min_edge" in breakdown.reasons

    # 30 bps over the same horizon clears the once-per-trade hurdle.
    boundary = _edge(expected_return=0.0030, horizon_days=4)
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
    """I2: an entry is a LIMIT order priced by its PASSING breakdown -- or none.

    The retired adapter fabricated a limit from ``latest_price * (1 - offset)``
    when no breakdown existed (so an entry could be priced without ever passing
    the hurdle) and let ``signal.limit_price`` override the approved price.
    Both are gone: no passing breakdown => no order, and the breakdown's shaped
    limit always wins.
    """
    # (a) No breakdown at all: there is no approved price, so no order.
    assert (
        convert_weight_delta_to_order_intent(
            symbol="AAA",
            delta_weight=0.10,
            snapshot=_Snap(),
            latest_price=MID,
            signal=_signal(),
        )
        is None
    )

    # (b) A breakdown that REJECTED the entry cannot authorize one either.
    rejected = _edge(expected_return=0.0001)
    assert rejected.allowed is False
    assert (
        convert_weight_delta_to_order_intent(
            symbol="AAA",
            delta_weight=0.10,
            snapshot=_Snap(),
            latest_price=MID,
            signal=_signal(),
            edge=rejected,
        )
        is None
    )

    # (c) A PASSING breakdown shapes a finite LIMIT price.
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
    assert shaped.limit_price > 0.0
    assert shaped.reduce_only is False
    assert shaped.post_only is True

    # (d) A signal limit price can NEVER override the breakdown's shaped limit.
    explicit = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.10,
        snapshot=_Snap(),
        latest_price=MID,
        signal=_signal(limit_price=99.5),
        edge=breakdown,
    )
    assert explicit is not None
    assert explicit.limit_price == pytest.approx(breakdown.limit_price_buy)
    assert explicit.limit_price != pytest.approx(99.5)

    # (e) Another symbol's breakdown is not this entry's evidence.
    assert (
        convert_weight_delta_to_order_intent(
            symbol="AAA",
            delta_weight=0.10,
            snapshot=_Snap(),
            latest_price=MID,
            signal=_signal(),
            edge=_edge(symbol="BBB", urgency=0.10),
        )
        is None
    )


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
        # ATR well above the slippage floor: the ATR term, not the floor, prices
        # both the live hurdle and the replay.
        (8.0, config.EQUITY_COMMISSION_BPS, 0.5, 500.0, "AAA"),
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
        quote_age_seconds=0.0,
    )
    # The replay model takes the live FLOOR and the live ATR coefficient -- it
    # must NOT be handed a pre-baked one-way slippage number, or the ATR
    # scaling would be paid once instead of twice.
    replay_costs = CostModel(
        spread_bps=spread_bps,
        commission_bps=commission_bps,
        slippage_bps=live_costs.slippage_min_bps,
        k_atr=live_costs.k_atr,
        venue_fee_bps=venue_bps,
        safety_margin_bps=live_costs.safety_margin_bps,
        per_symbol_commission_bps={},
    )

    assert replay_costs.round_trip_cost_bps(symbol, atr_bps=atr_bps) == pytest.approx(
        breakdown.all_in_cost_bps, abs=1e-9
    )
    assert replay_costs.round_trip_cost_bps(symbol, atr_bps=atr_bps) == pytest.approx(
        live_costs.all_in_round_trip_bps(
            spread_bps=spread_bps, atr_bps=atr_bps, symbol=symbol
        ),
        abs=1e-9,
    )
    # The projection back to the live model keeps the same inputs.
    projected = replay_costs.to_symbol_cost_model()
    assert projected.k_atr == pytest.approx(live_costs.k_atr)
    assert projected.slippage_min_bps == pytest.approx(live_costs.slippage_min_bps)
    assert projected.all_in_round_trip_bps(
        spread_bps=spread_bps, atr_bps=atr_bps, symbol=symbol
    ) == pytest.approx(breakdown.all_in_cost_bps, abs=1e-9)
    # And the same additive formula is what both of them call.
    assert all_in_round_trip_cost_bps(
        spread_bps=spread_bps,
        commission_bps_per_side=commission_bps,
        slippage_bps_per_side=live_costs.slippage_bps_one_way(atr_bps),
        safety_margin_bps=live_costs.safety_margin_bps,
        venue_fee_bps_per_side=venue_bps,
    ) == pytest.approx(breakdown.all_in_cost_bps, abs=1e-9)


def test_replay_fill_price_and_slippage_reflect_atr_bps() -> None:
    """F2: ``execution_price`` / ``_execute_fill`` price the supplied ATR."""
    live = SymbolCostModel()
    replay = CostModel(
        spread_bps=5.0,
        commission_bps=live.commission_bps,
        slippage_bps=live.slippage_min_bps,
        k_atr=live.k_atr,
        venue_fee_bps=live.venue_fee_bps,
    )
    one_way_bps = 2.5 + live.slippage_bps_one_way(500.0)  # 2.5 + 50 = 52.5
    assert live.slippage_bps_one_way(500.0) == pytest.approx(50.0)

    assert replay.execution_price("buy", MID) == pytest.approx(MID * 1.00045)
    assert replay.execution_price("buy", MID, atr_bps=500.0) == pytest.approx(
        MID * (1.0 + one_way_bps / 10_000.0)
    )
    assert replay.execution_price("sell", MID, atr_bps=500.0) == pytest.approx(
        MID * (1.0 - one_way_bps / 10_000.0)
    )
    # A missing/negative ATR pays the floor, never zero.
    assert replay.slippage_bps_for("AAA", atr_bps=0.0) == pytest.approx(
        live.slippage_min_bps
    )
    assert replay.slippage_bps_for("AAA", atr_bps=None) == pytest.approx(
        live.slippage_min_bps
    )
    assert replay.slippage_bps_for("AAA", atr_bps=-5.0) == pytest.approx(
        live.slippage_min_bps
    )

    trade = _execute_fill(
        decision_time=pd.Timestamp("2026-01-05 14:30", tz="UTC"),
        ts=pd.Timestamp("2026-01-05 15:30", tz="UTC"),
        symbol="AAA",
        side="buy",
        qty=10.0,
        reference_price=MID,
        costs=replay,
        target_weight=0.5,
        atr_bps=500.0,
    )

    assert trade["price"] == pytest.approx(MID * (1.0 + one_way_bps / 10_000.0))
    assert trade["slippage"] == pytest.approx(10.0 * MID * 50.0 / 10_000.0)
    assert trade["spread"] == pytest.approx(10.0 * MID * 2.5 / 10_000.0)
    assert trade["total_cost"] == pytest.approx(
        trade["commission"] + trade["spread"] + trade["slippage"] + trade["venue_fee"]
    )

    floored = _execute_fill(
        decision_time=pd.Timestamp("2026-01-05 14:30", tz="UTC"),
        ts=pd.Timestamp("2026-01-05 15:30", tz="UTC"),
        symbol="AAA",
        side="buy",
        qty=10.0,
        reference_price=MID,
        costs=replay,
        target_weight=0.5,
    )
    assert floored["slippage"] == pytest.approx(10.0 * MID * 2.0 / 10_000.0)


def test_participation_cap() -> None:
    assert cap_quantity_by_participation(100.0, 1_000.0) == pytest.approx(20.0)
    assert cap_quantity_by_participation(100.0, 100.0, 0.02) == pytest.approx(2.0)
    # A known zero volume absorbs nothing; an unknown volume cannot be capped.
    assert cap_quantity_by_participation(100.0, 0.0) == 0.0
    assert cap_quantity_by_participation(100.0, None) == pytest.approx(100.0)
    assert cap_quantity_by_participation(100.0, float("nan")) == pytest.approx(100.0)

    # Wired through the intent: the hard MAX_POSITION_SIZE cap allows $5 at
    # $100 (0.05 shares), but a 1-share bar only absorbs 2% (0.02 shares).
    # An entry now requires a passing breakdown (I2), so one is supplied.
    edge = _edge(urgency=0.10)
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.10,
        snapshot=_Snap(equity=1_000.0),
        latest_price=MID,
        signal=_signal(),
        edge=edge,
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
        edge=edge,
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


# ---------------------------------------------------------------------------
# Sub-task 0A-3 regressions: I1 (hurdle authority) / I3 (quote freshness) /
# I6 (one causal ATR, crypto commission, participation cap)
# ---------------------------------------------------------------------------


class _QuoteStore(_Store):
    """`_Store` exposing a REAL bid/ask book (plus its age) to the executor."""

    def __init__(
        self,
        *,
        bid: float | None,
        ask: float | None,
        quote_age_seconds: float | None = 0.0,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.bid = bid
        self.ask = ask
        self.quote_age_seconds = quote_age_seconds

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        snapshot = super().build_intraday_snapshot(
            symbols=symbols, as_of=as_of, lookback_minutes=lookback_minutes
        )
        frame = snapshot.frame
        frame["bid"] = float("nan") if self.bid is None else float(self.bid)
        frame["ask"] = float("nan") if self.ask is None else float(self.ask)
        if self.quote_age_seconds is None:
            frame["quote_age_seconds"] = float("nan")
        else:
            frame["quote_age_seconds"] = float(self.quote_age_seconds)
        return snapshot


def _store_quote_frame(**overrides):
    """A one-row feature Series as ``quote_for_edge`` receives it."""
    row = {
        "last_price": MID,
        "spread_bps": 5.0,
        "spread_bps_missing": 0.0,
    }
    row.update(overrides)
    return pd.Series(row)


def test_quote_for_edge_reports_crossed_and_missing_books() -> None:
    """I3: the venue's own book is never silently replaced by a spread guess."""
    crossed = quote_for_edge(
        _store_quote_frame(bid=ASK, ask=BID), MID
    )
    assert crossed == (ASK, BID, "crossed_quote")

    # A one-sided/zero book is MISSING, never a fall-through to ``spread_bps``.
    for bid, ask in [(None, ASK), (BID, None), (0.0, ASK), (BID, float("nan"))]:
        assert quote_for_edge(
            _store_quote_frame(bid=bid, ask=ask), MID
        ) == (None, None, "missing_quote")

    # A lone ``spread_bps`` -- even a healthy, strictly positive one -- is NOT
    # a book: there are no executable prices in it (SPEC-W2-04 I3).
    spread_only = quote_for_edge(_store_quote_frame(), MID)
    assert spread_only == (None, None, "missing_quote")

    # ... and a 0.0 spread is the store's NaN fill, never a free book.
    zero = quote_for_edge(
        _store_quote_frame(spread_bps=0.0, spread_bps_missing=0.0), MID
    )
    assert zero == (None, None, "missing_quote")
    # Explicitly flagged missing, with a residual value, fails closed too.
    flagged = quote_for_edge(
        _store_quote_frame(spread_bps=5.0, spread_bps_missing=1.0), MID
    )
    assert flagged == (None, None, "missing_quote")


def test_evaluate_net_edge_never_prices_a_crossed_or_missing_book() -> None:
    """I5: no quote => NaN cost/limits, never a fabricated zero-spread cost."""
    for kwargs in ({"bid": ASK, "ask": BID}, {"bid": None, "ask": None}):
        breakdown = _edge(**kwargs)
        assert breakdown.allowed is False
        assert math.isnan(breakdown.half_spread_bps)
        assert math.isnan(breakdown.all_in_cost_bps)
        assert math.isnan(breakdown.net_edge_bps)
        assert math.isnan(breakdown.spread_bps)
        assert breakdown.limit_price_buy is None
        assert breakdown.limit_price_sell is None


def test_executor_refuses_a_crossed_book(tmp_path) -> None:
    """A crossed book reaches the hurdle AS crossed and the entry is refused."""
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1_000.0),
        matrix,
        _QuoteStore(bid=ASK, ask=BID),
    )

    assert _buy(executor, matrix) is None

    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "crossed_quote" in breakdown.reasons
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "crossed_quote"


def test_executor_refuses_a_one_sided_book(tmp_path) -> None:
    """A missing leg is ``missing_quote`` even when ``spread_bps`` is healthy."""
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1_000.0),
        matrix,
        _QuoteStore(bid=None, ask=ASK),
    )

    assert _buy(executor, matrix) is None
    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "missing_quote" in breakdown.reasons
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "missing_quote"


def test_stale_quote_age_blocks_even_with_a_fresh_last_price(tmp_path) -> None:
    """I3: a 30-day-old bid/ask cannot be laundered by a 0s-old price."""
    thirty_days = 30 * 24 * 60 * 60.0
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1_000.0),
        matrix,
        _QuoteStore(bid=BID, ask=ASK, quote_age_seconds=thirty_days, price_age_seconds=0.0),
    )

    assert _buy(executor, matrix) is None

    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "stale_quote" in breakdown.reasons
    # The price really was fresh: only the book was old.
    assert executor._last_price_telemetry["AAA"]["price_age_seconds"] == 0.0
    assert breakdown.quote_age_seconds == pytest.approx(thirty_days)


def test_point_in_time_store_reports_a_30_day_old_book_as_stale(tmp_path) -> None:
    """The STORE's own quote age (bid/ask records) reaches the hurdle (I3)."""
    from src.data import PointInTimeFeatureStore, PointInTimeRecord

    store = PointInTimeFeatureStore(storage_path=str(tmp_path / "store.json"))
    as_of = NOW
    records = []
    # A FRESH bar close ...
    records.append(
        PointInTimeRecord(
            event_time=as_of - timedelta(hours=1),
            available_at=as_of,
            source="alpaca",
            entity_id="AAA",
            field="close",
            value=MID,
            revision_id=f"AAA:{as_of.isoformat()}",
        )
    )
    # ... and a 30-day-old quoted book.
    quoted_at = as_of - timedelta(days=30)
    for field, value in (("bid", BID), ("ask", ASK)):
        records.append(
            PointInTimeRecord(
                event_time=quoted_at,
                available_at=quoted_at,
                source="alpaca",
                entity_id="AAA",
                field=field,
                value=value,
                revision_id=f"AAA:{quoted_at.isoformat()}:{field}",
            )
        )
    assert store.upsert_records(records) == len(records)

    features = store.build_intraday_snapshot(
        symbols=["AAA"], as_of=as_of, lookback_minutes=24 * 60
    ).frame.loc["AAA"]

    assert features["last_price"] == pytest.approx(MID)
    assert features["price_age_seconds"] == pytest.approx(0.0)
    assert features["quote_age_seconds"] == pytest.approx(30 * 24 * 3600.0)
    # A stale book has NO honest spread (it must not look cheap): the store
    # reports it as MISSING (NaN fill + 1.0 indicator), never as a 0 bps book.
    assert features["spread_bps_missing"] == 1.0
    assert features["spread_bps"] == 0.0

    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(tmp_path, _TelemetryBroker(equity=1_000.0), matrix, store)

    assert _buy(executor, matrix) is None
    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "stale_quote" in breakdown.reasons
    assert executor._last_price_telemetry["AAA"]["quote_source"] == "quote"


def test_crossed_and_stale_store_book_never_yields_a_spread(tmp_path) -> None:
    """A crossed OR stale store book reports NaN ``spread_bps`` (I3/I5)."""
    from src.data import PointInTimeFeatureStore, PointInTimeRecord

    as_of = NOW
    for bid, ask, quoted_delta, expect_crossed in [
        (ASK, BID, timedelta(seconds=1), True),
        (BID, ASK, timedelta(days=30), False),
    ]:
        store = PointInTimeFeatureStore(storage_path=str(tmp_path / "store.json"))
        quoted_at = as_of - quoted_delta
        records = [
            PointInTimeRecord(
                event_time=as_of - timedelta(hours=1),
                available_at=as_of,
                source="alpaca",
                entity_id="AAA",
                field="close",
                value=MID,
                revision_id=f"AAA:{as_of.isoformat()}",
            )
        ]
        for field, value in (("bid", bid), ("ask", ask)):
            records.append(
                PointInTimeRecord(
                    event_time=quoted_at,
                    available_at=quoted_at,
                    source="alpaca",
                    entity_id="AAA",
                    field=field,
                    value=value,
                    revision_id=f"AAA:{quoted_at.isoformat()}:{field}",
                )
            )
        store.upsert_records(records)
        features = store.build_intraday_snapshot(
            symbols=["AAA"], as_of=as_of, lookback_minutes=24 * 60
        ).frame.loc["AAA"]
        assert features["bid_missing"] == 0.0
        # No honest spread: reported MISSING (0.0 is the NaN fill, flagged 1.0).
        assert features["spread_bps_missing"] == 1.0
        assert features["spread_bps"] == 0.0
        _, _, source = quote_for_edge(features, float(features["last_price"]))
        assert source == ("crossed_quote" if expect_crossed else "quote")


def test_negative_quote_age_and_future_timestamp_fail_closed(tmp_path) -> None:
    """I3: a future-dated quote is unprovable, not the freshest possible book."""
    negative = _edge(quote_age_seconds=-30.0)
    assert negative.allowed is False
    assert "stale_quote" in negative.reasons

    future = _edge(quote_age_seconds=-0.5)
    assert future.allowed is False
    assert "stale_quote" in future.reasons

    # The same rule applies through the executor adapter (negative store age).
    matrix = _alloc({"AAA": _target(expected_return=0.05, horizon_days=1)})
    executor, _, _ = _executor(
        tmp_path,
        _TelemetryBroker(equity=1_000.0),
        matrix,
        _QuoteStore(bid=BID, ask=ASK, quote_age_seconds=-30.0),
    )
    assert _buy(executor, matrix) is None
    breakdown = executor._last_edge_breakdown["AAA"]
    assert breakdown.allowed is False
    assert "stale_quote" in breakdown.reasons


def test_live_and_replay_causal_atr_agree_on_a_moving_close_frame() -> None:
    """I6: ONE causal ATR definition for live and replay, even as close moves."""
    from src.edge import ATR_LOOKBACK_BARS, causal_atr_bps
    from src.execution import _causal_atr_bps_from_bars
    from src.replay import _causal_atr_bps as replay_causal_atr_bps

    index = pd.date_range("2026-01-05 14:00", periods=4, freq="h", tz="UTC")
    bars = pd.DataFrame(
        {
            # close CHANGES every bar: normalising the whole window by the last
            # close (the retired live formula) would give a different number.
            "close": [100.0, 105.0, 110.5, 120.0],
            "high": [101.0, 107.0, 113.0, 123.0],
            "low": [99.0, 103.0, 108.0, 117.0],
            "volume": [1_000.0] * 4,
        },
        index=index,
    )

    live = _causal_atr_bps_from_bars(bars, lookback=ATR_LOOKBACK_BARS)
    replay = replay_causal_atr_bps(bars, index[-1], lookback=ATR_LOOKBACK_BARS)
    shared = causal_atr_bps(bars, index[-1], lookback=ATR_LOOKBACK_BARS)

    assert live is not None and replay is not None and shared is not None
    assert replay == pytest.approx(live, abs=1e-9)
    assert shared == pytest.approx(live, abs=1e-9)
    # Per-bar true range in bps of THAT bar's OWN close, averaged over the bars:
    #   bar0: 2/100      bar1: max(4, |107-100|)/105
    #   bar2: max(5, |113-105|)/110.5      bar3: max(6, |123-110.5|)/120
    expected_bps = (
        (2.0 / 100.0 + 7.0 / 105.0 + 8.0 / 110.5 + 12.5 / 120.0)
        / 4.0
        * 10_000.0
    )
    assert live == pytest.approx(expected_bps, abs=1e-9)
    # ... which is NOT the retired live formula (whole window over the LAST
    # close): that one would have reported 614.58 bps for this frame.
    retired_live_bps = ((2.0 + 7.0 + 8.0 + 12.5) / 4.0) / 120.0 * 10_000.0
    assert retired_live_bps == pytest.approx(614.5833333, abs=1e-6)
    assert live != pytest.approx(retired_live_bps, abs=1e-3)

    # Causal: a decision at bar 1 cannot see bars 2-3.
    early_live = _causal_atr_bps_from_bars(bars.iloc[:2], lookback=ATR_LOOKBACK_BARS)
    early_replay = replay_causal_atr_bps(bars, index[1])
    assert early_live == pytest.approx(early_replay, abs=1e-9)
    assert early_live == pytest.approx(
        (2.0 / 100.0 + 7.0 / 105.0) / 2.0 * 10_000.0, abs=1e-9
    )

    # One bar is not a statistic: both report "no ATR" (=> the slippage floor).
    assert _causal_atr_bps_from_bars(bars.iloc[:1]) is None
    assert replay_causal_atr_bps(bars, index[0]) is None

    # A close-only frame has no honest range on either side.
    close_only = bars[["close"]]
    assert _causal_atr_bps_from_bars(close_only) is None
    assert replay_causal_atr_bps(close_only, index[-1]) is None


def test_live_and_replay_causal_atr_agree_at_2625_bps() -> None:
    """A frame whose every bar is a 2625 bps true range => 2625 bps everywhere."""
    from src.edge import causal_atr_bps
    from src.execution import _causal_atr_bps_from_bars
    from src.replay import _causal_atr_bps as replay_causal_atr_bps

    closes = [100.0, 101.0, 102.0, 103.0]
    # d = 0.13125 * close => true range = 0.2625 * close = 2625 bps of that close.
    half_range = [close * 0.13125 for close in closes]
    index = pd.date_range("2026-01-05 14:00", periods=4, freq="h", tz="UTC")
    bars = pd.DataFrame(
        {
            "close": closes,
            "high": [c + d for c, d in zip(closes, half_range)],
            "low": [c - d for c, d in zip(closes, half_range)],
            "volume": [1_000.0] * 4,
        },
        index=index,
    )

    live = _causal_atr_bps_from_bars(bars)
    replay = replay_causal_atr_bps(bars, index[-1])
    shared = causal_atr_bps(bars, index[-1])

    assert live == pytest.approx(2_625.0, abs=1e-6)
    assert replay == pytest.approx(2_625.0, abs=1e-6)
    assert shared == pytest.approx(2_625.0, abs=1e-6)
    assert live == replay == shared


def test_crypto_commission_defaults_to_the_crypto_rate() -> None:
    """I6: a crypto pair is never priced commission-free by a default model."""
    model = SymbolCostModel()

    assert model.commission_bps_for("BTC/USD") == pytest.approx(
        config.CRYPTO_COMMISSION_BPS
    )
    assert model.commission_bps_for("BTC/USD") == pytest.approx(15.0)
    # Alias spellings resolve to the same instrument.
    assert model.commission_bps_for("btc-usd") == pytest.approx(
        config.CRYPTO_COMMISSION_BPS
    )
    assert model.commission_bps_for("ETH/USD") == pytest.approx(
        config.CRYPTO_COMMISSION_BPS
    )
    # Equities keep the (zero) equity commission.
    assert model.commission_bps_for("AAA") == pytest.approx(
        config.EQUITY_COMMISSION_BPS
    )

    # An explicit per-symbol override still wins, under either spelling.
    overridden = SymbolCostModel(per_symbol_commission_bps={"BTC/USD": 7.5})
    assert overridden.commission_bps_for("BTC-USD") == pytest.approx(7.5)
    # A non-default model is never silently repriced as crypto.
    custom = SymbolCostModel(commission_bps=3.0)
    assert custom.commission_bps_for("BTC/USD") == pytest.approx(3.0)
    # And the crypto rate reaches the round-trip cost of a real breakdown.
    crypto = _edge(symbol="BTC/USD")
    assert crypto.commission_bps_round_trip == pytest.approx(
        2.0 * config.CRYPTO_COMMISSION_BPS
    )


# ---------------------------------------------------------------------------
# Sub-task 0A-4a: reproducible thresholds, honest zero volume, latest-bar ATR
# ---------------------------------------------------------------------------


def test_edge_breakdown_records_the_thresholds_it_was_judged_against() -> None:
    """I5: the verdict carries the hurdles, so a config change is auditable."""
    breakdown = _edge()
    payload = breakdown.as_dict()

    for field, expected in (
        # 0A-6 / I1: the recorded floor is the UNIVERSAL one (no per-symbol
        # override can weaken it).
        ("min_edge_bps_per_day", config.MIN_TRADE_EDGE_BPS),
        ("max_spread_bps", config.MAX_SPREAD_BPS),
        ("max_quote_age_seconds", config.MAX_DATA_STALENESS_SECONDS),
        ("passive_offset_bps", config.PASSIVE_OFFSET_BPS),
        ("urgency_marketable_threshold", config.URGENCY_MARKETABLE_THRESHOLD),
    ):
        assert payload[field] == pytest.approx(float(expected))
        assert breakdown.to_dict()[field] == pytest.approx(float(expected))
        assert getattr(breakdown, field) == pytest.approx(float(expected))

    # The thresholds really are the ones enforced: a spread above
    # ``max_spread_bps`` is rejected while the reported threshold still says so.
    wide = evaluate_net_edge(
        expected_return=0.02,
        horizon_days=1,
        reference_price=MID,
        bid=MID * (1.0 - 0.0020),
        ask=MID * (1.0 + 0.0020),
        atr_bps=None,
        urgency=0.0,
        symbol="AAA",
        quote_age_seconds=0.0,
    )
    assert wide.allowed is False
    assert wide.max_spread_bps == pytest.approx(config.MAX_SPREAD_BPS)
    assert wide.spread_bps > wide.max_spread_bps


def test_participation_cap_rejects_a_negative_volume() -> None:
    """A negative volume is corrupt data: refuse it, never coerce it to 0."""
    with pytest.raises(ValueError):
        cap_quantity_by_participation(100.0, -1.0)


def test_causal_atr_is_none_when_the_latest_bar_is_corrupt() -> None:
    """0A-4a: a corrupt decision bar must NOT inherit an older bar's ATR."""
    from src.edge import causal_atr_bps

    index = pd.date_range("2026-01-05 14:00", periods=4, freq="h", tz="UTC")
    healthy = pd.DataFrame(
        {
            "close": [100.0, 101.0, 102.0, 103.0],
            "high": [100.13, 101.13, 102.13, 103.13],
            "low": [99.87, 100.87, 101.87, 102.87],
            "volume": [1_000.0] * 4,
        },
        index=index,
    )
    # Bars 0-2 give a real ATR; a decision at bar 3 with corrupt evidence must
    # report "unknown" instead of reusing that earlier window's value.
    known = causal_atr_bps(healthy, index[2])
    assert known is not None and known > 0.0
    assert causal_atr_bps(healthy, index[3]) == pytest.approx(known, rel=0.5)

    for column, broken in (
        ("close", float("nan")),
        ("close", 0.0),
        ("close", -103.0),
        ("high", float("nan")),
        ("low", float("nan")),
    ):
        corrupt = healthy.copy()
        corrupt.loc[index[3], column] = broken
        assert causal_atr_bps(corrupt, index[3]) is None, (column, broken)

    # A published atr_bps column is range evidence too: a NaN on the decision
    # bar is equally unknown.
    published = pd.DataFrame(
        {"atr_bps": [10.0, 20.0, 30.0, float("nan")]}, index=index
    )
    assert causal_atr_bps(published, index[2]) == pytest.approx(20.0)
    assert causal_atr_bps(published, index[3]) is None


def test_fractional_artifact_horizon_is_not_truncated() -> None:
    """0A-4a: ``1.9`` days of metadata is not ``1`` day of hurdle.

    The artifact's ``horizon_days`` scales the entry hurdle
    (``MIN_TRADE_EDGE_BPS * horizon``), so silently truncating a fractional
    value would invent a hurdle the model never declared. Lives here because
    ``src.edge`` is the consumer of that horizon.
    """
    from src.model_io import _meta_horizon_days

    assert _meta_horizon_days(1.9) is None
    assert _meta_horizon_days(-0.5) is None
    assert _meta_horizon_days(2.0) == 2
    assert _meta_horizon_days(3) == 3
    assert _meta_horizon_days("3") == 3
    assert _meta_horizon_days("1.9") is None
    assert _meta_horizon_days(None) is None
    assert _meta_horizon_days(True) is None
    assert _meta_horizon_days(0) is None


# ---------------------------------------------------------------------------
# Sub-task 0A-6 (I1): the per-DAY floor is UNIVERSAL -- no per-symbol override
# ---------------------------------------------------------------------------


def test_every_symbol_pays_the_universal_min_trade_edge_floor() -> None:
    """I1: every symbol is judged against ``MIN_TRADE_EDGE_BPS``, no override.

    ``SymbolCostModel`` no longer carries a ``min_edge_bps_per_day`` override: an
    instrument cannot declare a 1 bp/day floor and clear a hurdle no equity
    entry would. The floor is ``MIN_TRADE_EDGE_BPS`` for EVERY symbol, scaled
    only by the declared horizon, and it is recorded on the verdict.

    NOTE (SPEC-W2-05): the SGOV treasury sweep is NOT a case of this function.
    A cash rotation claims no ``expected_return`` at all (the fabricated
    ``SWEEP_EXPECTED_RETURN`` knob is retired) and is priced only through
    ``shape_limit_prices_and_costs``; the symbols here are ordinary alpha
    entries.
    """
    # The private-floor escape hatch is gone, not merely defaulted.
    assert not hasattr(SymbolCostModel(), "min_edge_bps_per_day")
    assert "min_edge_bps_per_day" not in SymbolCostModel().cost_inputs()

    # 43.15 bps of modelled return over 30 days is 43.15 bps against
    # 11 bps all-in + max(15, 1.5 * 30 = 45) = 56 bps -> REFUSED.
    long_horizon = _edge(
        expected_return=0.00431507,
        horizon_days=30,
        bid=99.99,
        ask=100.01,
        reference_price=100.0,
    )
    assert long_horizon.min_edge_bps_per_day == pytest.approx(
        config.MIN_TRADE_EDGE_BPS
    )
    assert long_horizon.expected_return_bps == pytest.approx(43.1507, abs=1e-4)
    assert "below_min_edge" in long_horizon.reasons
    assert long_horizon.allowed is False

    # The SAME universal once-per-trade floor over a 1-day horizon is
    # 11 bps all-in + 15 bps = 26 bps: a 27 bps claim clears it.
    short_horizon = _edge(
        expected_return=0.0027,
        horizon_days=1,
        bid=99.99,
        ask=100.01,
        reference_price=100.0,
    )
    assert short_horizon.min_edge_bps_per_day == pytest.approx(
        config.MIN_TRADE_EDGE_BPS
    )
    assert short_horizon.all_in_cost_bps == pytest.approx(11.0)
    assert short_horizon.net_edge_bps == pytest.approx(16.0)
    assert "below_min_edge" not in short_horizon.reasons
    assert short_horizon.allowed is True

    # One bp under the universal floor is still refused, even on a book whose
    # measured all-in cost a 9.9 bps claim would clear.
    below_floor = _edge(
        expected_return=0.0010 - 0.00001,
        horizon_days=1,
        bid=100.0,
        ask=100.0,
    )
    assert "below_min_edge" in below_floor.reasons
    assert below_floor.allowed is False

    # SPEC-W2-05: the sweep's fabricated carry/horizon knobs are GONE -- a
    # treasury rotation has no ``expected_return`` to feed this gate at all.
    assert not hasattr(config, "SWEEP_EXPECTED_RETURN")
    assert not hasattr(config, "SWEEP_HORIZON_DAYS")
    assert not hasattr(config, "SWEEP_MIN_YIELD_BPS_PER_DAY")
    assert not hasattr(config, "SWEEP_ANNUALIZED_YIELD")


# ---------------------------------------------------------------------------
# Sub-task 0A-5 (I5): the marketable-spread threshold is part of the verdict
# ---------------------------------------------------------------------------


def test_edge_breakdown_records_the_marketable_spread_threshold() -> None:
    """I5: the passive/marketable cut-off must be auditable per decision."""
    breakdown = _edge()

    assert breakdown.marketable_max_spread_bps == pytest.approx(
        float(config.MARKETABLE_MAX_SPREAD_BPS)
    )
    assert breakdown.as_dict()["marketable_max_spread_bps"] == pytest.approx(
        float(config.MARKETABLE_MAX_SPREAD_BPS)
    )
    assert breakdown.to_dict()["marketable_max_spread_bps"] == pytest.approx(
        float(config.MARKETABLE_MAX_SPREAD_BPS)
    )
    # A book wider than the marketable threshold is posted PASSIVELY, and the
    # recorded threshold is exactly the one that decided it.
    wide_but_legal = evaluate_net_edge(
        expected_return=0.0500,
        horizon_days=1,
        reference_price=MID,
        bid=MID * (1.0 - 0.0010),
        ask=MID * (1.0 + 0.0010),
        atr_bps=None,
        urgency=1.0,
        symbol="AAA",
        quote_age_seconds=0.0,
    )
    assert wide_but_legal.spread_bps > wide_but_legal.marketable_max_spread_bps
    assert "passive_limit" in wide_but_legal.reasons


# ---------------------------------------------------------------------------
# Sub-task 0A-5 (I6): a PARTIAL corrupt bar has no true range at all
# ---------------------------------------------------------------------------


def _partial_corrupt_frame() -> pd.DataFrame:
    index = pd.date_range("2026-01-05 14:00", periods=4, freq="h", tz="UTC")
    frame = pd.DataFrame(
        {
            "close": [100.0, 101.0, 102.0, 103.0],
            "high": [100.13, 101.13, 102.13, 103.13],
            "low": [99.87, 100.87, 101.87, 102.87],
            "volume": [1_000.0] * 4,
        },
        index=index,
    )
    # A HALF-published bar: ``high`` is missing while ``low`` is present and 13
    # points below the previous close. ``max(axis=1, skipna=True)`` used to
    # report |low - prev_close| as this bar's true range -- a fabricated 1,100+
    # bps volatility priced into the fill.
    frame.loc[index[3], "high"] = float("nan")
    frame.loc[index[3], "low"] = 90.0
    return frame


def test_a_partial_corrupt_bar_has_no_true_range() -> None:
    """I6: both legs are required; a lone ``low`` is not a range."""
    from src.edge import causal_atr_series, true_range_bps_series

    frame = _partial_corrupt_frame()
    ranges = true_range_bps_series(frame)
    assert ranges is not None
    assert ranges.iloc[:3].notna().all()
    assert math.isnan(float(ranges.iloc[3]))

    from src.edge import causal_atr_bps

    # The corrupt decision bar reports UNKNOWN volatility (-> slippage floor),
    # never the rolling mean of the older bars and never |low - prev_close|.
    assert causal_atr_bps(frame, frame.index[3]) is None
    assert causal_atr_bps(frame, frame.index[2]) is not None

    series = causal_atr_series(frame)
    assert math.isnan(float(series.loc[frame.index[3]]))
    # Bar 0 has only ONE observation in its window (not a statistic); bars 1-2
    # are real averages and must not be poisoned by the corrupt bar 3.
    assert math.isnan(float(series.iloc[0]))
    assert series.iloc[1:3].notna().all()


def test_a_crossed_high_low_bar_has_no_true_range() -> None:
    """I6: ``high < low`` is corrupt data, not a (negative) range."""
    from src.edge import causal_atr_bps, true_range_bps_series

    index = pd.date_range("2026-01-05 14:00", periods=3, freq="h", tz="UTC")
    frame = pd.DataFrame(
        {
            "close": [100.0, 101.0, 102.0],
            "high": [100.13, 99.0, 102.13],
            "low": [99.87, 100.87, 101.87],
        },
        index=index,
    )
    ranges = true_range_bps_series(frame)
    assert ranges is not None
    assert math.isnan(float(ranges.iloc[1]))
    assert causal_atr_bps(frame, index[1]) is None
    assert causal_atr_bps(frame, index[2]) is not None
