"""SPEC-W1-10 (P0-C) -- true 24h rolling PnL on a persisted equity curve.

Required tests:

* ``::test_rolling_pnl_uses_24h_anchor`` -- exact ``equity_now - equity_24h``.
* ``::test_anchor_is_nearest_earlier_sample_not_oldest`` -- the anchor is the
  greatest sample at/before ``now - 24h``, not the oldest retained sample
  (invariant I3: the window never silently shortens).
* ``::test_missing_history_returns_none_and_blocks_entries`` -- ``None`` (never
  ``0.0``) and no new exposure.
* ``::test_window_incomplete_is_reported`` -- a 2h-old curve reports
  ``window_complete=False`` and the partial-window loss limit is still
  evaluated by the risk machine.

Adversarial additions: corrupt/truncated JSONL tails, invalid equity values,
atomic-write failure, the persisted ``equity_anchor`` fallback, clock skew,
pruning (which must never drop the anchor it just used) and the sample cap.
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone

import pytest

import config
from src.data import PointInTimeRecord
from src.guardrails import RiskLimits, RiskPolicy, RiskState, RiskStateMachine
from src.strategist import AllocationMatrix
from src.tactical_executor import TacticalExecutor
from tests.conftest import MockBroker

NOW = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
WINDOW = timedelta(hours=config.ROLLING_PNL_WINDOW_HOURS)


class _Snap:
    """Minimal portfolio snapshot (equity is all rolling PnL needs)."""

    def __init__(self, equity, *, positions=None) -> None:
        self.equity = equity
        self.positions = positions or {}
        self.internal_weights = {}
        self.gross_exposure = 0.0
        self.net_exposure = 0.0
        self.realized_pnl = 0.0
        self.unrealized_pnl = 0.0

    def weight(self, symbol):
        return 0.0


class _Broker(MockBroker):
    """Broker double with honest risk telemetry (unknown telemetry fails closed)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = 0
        self.api_error_rate = 0.0


class _RiskMachineDouble:
    def __init__(self, equity_anchor=None) -> None:
        self.equity_anchor = equity_anchor
        self.high_watermark_equity = None


class _ValidRegistry:
    """In-memory ``ModelRegistry`` double with a callable ``verify()``.

    ``TacticalExecutor`` requires one (SPEC-W1-07), so every construction in
    this module supplies it explicitly (there is no permissive path).
    """

    def verify(self, required_roles) -> None:
        return None


def _write_curve(path: str, samples: list[tuple[datetime, float]]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for ts, equity in samples:
            fh.write(json.dumps({"ts": ts.isoformat(), "equity": equity}) + "\n")


def _read_curve(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


_UNSET = object()


def _executor(
    tmp_path,
    *,
    curve: list[tuple[datetime, float]] | None = None,
    risk=None,
    broker=None,
    equity_curve_path=_UNSET,
    write_curve: bool = True,
) -> TacticalExecutor:
    """Build an executor; pass ``equity_curve_path=None`` for the config default."""
    path = (
        str(tmp_path / "equity_curve.jsonl")
        if equity_curve_path is _UNSET
        else equity_curve_path
    )
    if write_curve and path:
        _write_curve(path, curve or [])
    return TacticalExecutor(
        strategist=None,
        portfolio_manager=None,
        feature_store=None,
        risk_machine=risk if risk is not None else _RiskMachineDouble(),
        broker=broker,
        model_registry=_ValidRegistry(),
        equity_curve_path=path,
    )


def _curve_path(executor: TacticalExecutor) -> str:
    return executor.equity_curve_path


# ---------------------------------------------------------------------------
# Required: 24h anchor semantics
# ---------------------------------------------------------------------------

def test_rolling_pnl_uses_24h_anchor(tmp_path) -> None:
    curve = [
        (NOW - timedelta(hours=30), 900.0),
        (NOW - WINDOW, 1000.0),  # exactly 24h ago -> THE anchor
        (NOW - timedelta(hours=5), 1050.0),
        (NOW - timedelta(hours=1), 1030.0),
    ]
    executor = _executor(tmp_path, curve=curve)

    pnl, complete = executor.rolling_pnl_status(_Snap(1080.0), NOW)

    assert pnl == pytest.approx(80.0)  # 1080 - 1000, not 1080 - 1030
    assert complete is True


def test_anchor_is_nearest_earlier_sample_not_oldest(tmp_path) -> None:
    curve = [
        (NOW - timedelta(hours=30), 900.0),  # oldest retained sample
        (NOW - timedelta(hours=26), 950.0),  # nearest sample at/before cutoff
        (NOW - timedelta(hours=23), 1100.0),  # younger than the cutoff
    ]
    executor = _executor(tmp_path, curve=curve)

    pnl, complete = executor.rolling_pnl_status(_Snap(1200.0), NOW)

    assert pnl == pytest.approx(250.0)  # 1200 - 950 (NOT 1200 - 900)
    assert complete is True


def test_missing_history_returns_none_and_blocks_entries(tmp_path) -> None:
    executor = _executor(tmp_path)  # empty curve file

    pnl, complete = executor.rolling_pnl_status(_Snap(1000.0), NOW)

    assert pnl is None
    assert complete is False
    assert executor._rolling_pnl(_Snap(1000.0), now=NOW) is None


def test_missing_curve_file_is_not_an_error(tmp_path) -> None:
    executor = _executor(
        tmp_path, equity_curve_path=str(tmp_path / "does_not_exist.jsonl")
    )

    assert executor.rolling_pnl_status(_Snap(1000.0), NOW) == (None, False)


def test_window_incomplete_is_reported(tmp_path) -> None:
    curve = [(NOW - timedelta(hours=2), 990.0)]
    executor = _executor(tmp_path, curve=curve)

    pnl, complete = executor.rolling_pnl_status(_Snap(1000.0), NOW)

    assert pnl == pytest.approx(10.0)  # partial window is still evaluated
    assert complete is False


def test_partial_window_limit_is_evaluated_by_risk_machine(tmp_path) -> None:
    curve = [(NOW - timedelta(hours=2), 990.0)]
    broker = _Broker(equity=1000.0)
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    executor = _executor(tmp_path, curve=curve, risk=risk, broker=broker)
    # SPEC-W7-01 reviewer B1: an allocation is not market data. The entry gate
    # needs a fresh EQUITY bar, so this test isolates the partial-window signal
    # instead of freezing on an empty feature store.
    executor.feature_store = type(
        "_FreshEquityStore",
        (),
        {
            "_by_key": {
                ("alpaca", "AAA", "close", NOW, "rev"): PointInTimeRecord(
                    event_time=NOW,
                    available_at=NOW,
                    source="alpaca",
                    entity_id="AAA",
                    field="close",
                    value=100.0,
                    revision_id="rev",
                )
            }
        },
    )()
    executor._allocation = AllocationMatrix(
        as_of=NOW,
        rows={},
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )

    metrics = executor.build_risk_metrics(_Snap(1000.0), [], now=NOW)
    decision = risk.evaluate(metrics)

    assert metrics.rolling_window_complete is False
    assert decision.state == RiskState.FREEZE_NEW_ENTRIES
    assert "window incomplete" in decision.reason


def test_risk_state_equity_anchor_is_the_fallback(tmp_path) -> None:
    risk = _RiskMachineDouble(
        equity_anchor={"ts": (NOW - timedelta(hours=25)).isoformat(), "equity": 950.0}
    )
    executor = _executor(tmp_path, risk=risk)  # no curve history at all

    pnl, complete = executor.rolling_pnl_status(_Snap(1000.0), NOW)

    assert pnl == pytest.approx(50.0)
    assert complete is True


def test_partial_risk_state_anchor_reports_incomplete_window(tmp_path) -> None:
    risk = _RiskMachineDouble(
        equity_anchor={"ts": (NOW - timedelta(hours=3)).isoformat(), "equity": 950.0}
    )
    executor = _executor(tmp_path, risk=risk)

    pnl, complete = executor.rolling_pnl_status(_Snap(1000.0), NOW)

    assert pnl == pytest.approx(50.0)
    assert complete is False


@pytest.mark.parametrize(
    "anchor",
    [
        None,
        "not-a-dict",
        {},
        {"ts": "not-a-date", "equity": 1000.0},
        {"ts": (NOW - timedelta(hours=30)).isoformat(), "equity": float("nan")},
        {"ts": (NOW - timedelta(hours=30)).isoformat(), "equity": -5.0},
        {"ts": (NOW - timedelta(hours=30)).isoformat(), "equity": 0.0},
        {"ts": (NOW + timedelta(hours=5)).isoformat(), "equity": 1000.0},
    ],
)
def test_invalid_risk_state_anchor_is_ignored(tmp_path, anchor) -> None:
    executor = _executor(tmp_path, risk=_RiskMachineDouble(equity_anchor=anchor))

    assert executor.rolling_pnl_status(_Snap(1000.0), NOW) == (None, False)


# ---------------------------------------------------------------------------
# Entry gating on unknown PnL
# ---------------------------------------------------------------------------

def _entry_executor(tmp_path, *, curve, broker) -> TacticalExecutor:
    from src.fifo import FIFOInventory
    from src.portfolio_manager import PortfolioManager
    from src.strategist import AllocationMatrix, TargetAllocation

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

    class _Strategist:
        model_registry = _ValidRegistry()

        def generate_allocation(self, *, as_of):
            raise AssertionError("not used")

    path = str(tmp_path / "equity_curve.jsonl")
    _write_curve(path, curve)
    executor = TacticalExecutor(
        strategist=_Strategist(),
        portfolio_manager=pm,
        feature_store=_entry_store(),
        risk_machine=risk,
        broker=broker,
        equity_curve_path=path,
    )
    executor._allocation = AllocationMatrix(
        as_of=NOW,
        rows={
            "AAA": TargetAllocation(
                symbol="AAA",
                target_weight=0.10,
                min_weight=0.0,
                max_weight=0.15,
                direction_bias="long",
                volatility_ceiling=0.12,
                rebalance_priority=0.1,
                horizon_days=1,
                as_of=NOW,
                expected_return=0.05,
            )
        },
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )
    return executor


def _entry_store():
    import pandas as pd

    from src.data import FeatureSnapshot

    class _Store:
        _by_key: dict = {}

        def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
            rows = {
                sym: {
                    "last_price": 100.0,
                    "price_age_seconds": 0.0,
                    # A REAL 5 bps book around 100.0 plus its own age: the
                    # entry hurdle accepts nothing less (SPEC-W2-04 I3).
                    "bid": 100.0 * (1.0 - 5.0 / 2.0 / 10_000.0),
                    "ask": 100.0 * (1.0 + 5.0 / 2.0 / 10_000.0),
                    "quote_age_seconds": 0.0,
                    "spread_bps": 5.0,
                    "vwap_distance": 0.0,
                    "order_flow_imbalance": 0.0,
                    "volume_percentile": 0.5,
                }
                for sym in symbols
            }
            return FeatureSnapshot(
                frame=pd.DataFrame.from_dict(rows, orient="index"),
                as_of=as_of,
                horizon="intraday",
                lineage={},
            )

    return _Store()


def _process(executor: TacticalExecutor):
    return executor.process_symbol(
        symbol="AAA",
        allocation=executor._allocation,  # type: ignore[attr-defined]
        risk_decision=executor.risk_machine.permissions_for_state(RiskState.NORMAL),
        now=NOW,
    )


def test_missing_history_blocks_new_entries(tmp_path, capsys) -> None:
    broker = _Broker(equity=1000.0)
    executor = _entry_executor(tmp_path, curve=[], broker=broker)
    executor.build_risk_metrics(executor.portfolio_manager.snapshot(), [], now=NOW)

    assert _process(executor) is None
    assert "rolling 24h PnL unknown" in capsys.readouterr().out
    assert executor._last_rolling_pnl_missing is True


def test_complete_window_allows_entries(tmp_path) -> None:
    broker = _Broker(equity=1000.0)
    curve = [(NOW - WINDOW, 1000.0)]
    executor = _entry_executor(tmp_path, curve=curve, broker=broker)
    executor.build_risk_metrics(executor.portfolio_manager.snapshot(), [], now=NOW)

    assert _process(executor) is not None
    assert executor._last_rolling_pnl_missing is False
    assert executor._last_rolling_window_complete is True


def test_incomplete_window_blocks_new_entries(tmp_path, capsys) -> None:
    broker = _Broker(equity=1000.0)
    curve = [(NOW - timedelta(hours=2), 1000.0)]
    executor = _entry_executor(tmp_path, curve=curve, broker=broker)
    executor.build_risk_metrics(executor.portfolio_manager.snapshot(), [], now=NOW)

    assert _process(executor) is None
    assert "window incomplete" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Persistence: append, prune, corrupt tails, atomicity
# ---------------------------------------------------------------------------

def test_current_sample_is_appended(tmp_path) -> None:
    executor = _executor(tmp_path, curve=[(NOW - timedelta(hours=25), 1000.0)])

    executor.rolling_pnl_status(_Snap(1010.0), NOW)

    samples = _read_curve(_curve_path(executor))
    assert samples[-1] == {"ts": NOW.isoformat(), "equity": 1010.0}


def test_samples_older_than_25h_are_pruned(tmp_path) -> None:
    curve = [
        (NOW - timedelta(hours=40), 800.0),
        (NOW - timedelta(hours=26), 850.0),
        (NOW - WINDOW, 1000.0),
        (NOW - timedelta(hours=1), 1020.0),
    ]
    executor = _executor(tmp_path, curve=curve)

    executor.rolling_pnl_status(_Snap(1030.0), NOW)

    timestamps = [sample["ts"] for sample in _read_curve(_curve_path(executor))]
    assert (NOW - timedelta(hours=40)).isoformat() not in timestamps
    assert (NOW - timedelta(hours=26)).isoformat() not in timestamps
    assert (NOW - WINDOW).isoformat() in timestamps  # the anchor survives
    assert NOW.isoformat() in timestamps


def test_pruning_never_drops_the_anchor_it_uses(tmp_path) -> None:
    # Sparse curve: the only anchor is 30h old (older than the 25h prune floor).
    curve = [(NOW - timedelta(hours=30), 900.0), (NOW - timedelta(hours=23), 1000.0)]
    executor = _executor(tmp_path, curve=curve)

    pnl, complete = executor.rolling_pnl_status(_Snap(1100.0), NOW)
    assert (pnl, complete) == (pytest.approx(200.0), True)

    # ... and the NEXT evaluation still resolves the same anchor.
    later = NOW + timedelta(minutes=1)
    pnl2, complete2 = executor.rolling_pnl_status(_Snap(1100.0), later)
    assert (pnl2, complete2) == (pytest.approx(200.0), True)
    assert (NOW - timedelta(hours=30)).isoformat() in [
        sample["ts"] for sample in _read_curve(_curve_path(executor))
    ]


def test_sample_count_is_capped(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "EQUITY_CURVE_MAX_SAMPLES", 5)
    curve = [(NOW - timedelta(hours=h), 1000.0 + h) for h in range(20, 0, -1)]
    executor = _executor(tmp_path, curve=curve)

    executor.rolling_pnl_status(_Snap(2000.0), NOW)

    samples = _read_curve(_curve_path(executor))
    # Newest N kept, plus the anchor that defines the (partial) window.
    assert len(samples) <= 6
    assert samples[-1] == {"ts": NOW.isoformat(), "equity": 2000.0}


def test_cap_keeps_the_anchor_even_at_a_tiny_cap(tmp_path, monkeypatch) -> None:
    # Degenerate configuration: the lock cap is far below the protected chain.
    # The cap still wins, but the anchor must never be silently dropped.
    monkeypatch.setattr(config, "EQUITY_CURVE_MAX_SAMPLES", 2)
    curve = [(NOW - timedelta(hours=30), 900.0), (NOW - timedelta(hours=23), 1000.0)]
    executor = _executor(tmp_path, curve=curve)

    pnl, complete = executor.rolling_pnl_status(_Snap(1100.0), NOW)

    assert (pnl, complete) == (pytest.approx(200.0), True)
    timestamps = [sample["ts"] for sample in _read_curve(_curve_path(executor))]
    assert len(timestamps) <= 2
    assert (NOW - timedelta(hours=30)).isoformat() in timestamps  # the anchor
    assert NOW.isoformat() in timestamps  # the freshest sample


def test_capped_curve_anchor_advances_across_subsequent_ticks(
    tmp_path, monkeypatch
) -> None:
    """SPEC-W1-10 reviewer gap: capping must not FREEZE the 24h anchor.

    A naive ``[anchor] + newest N`` cap keeps only the sample at/before the old
    cutoff plus the freshest tail, so once the cutoff advances no sample near the
    new cutoff exists and the anchor sticks forever (the 24h window silently
    stretches). Samples in the cutoff transition window must survive the cap, so
    5 consecutive ticks at the cap keep moving the anchor forward.
    """
    monkeypatch.setattr(config, "EQUITY_CURVE_MAX_SAMPLES", 60)
    # 5-minute samples across 26h (~312 samples) -> the cap is active.
    curve = [
        (NOW - timedelta(minutes=5 * minutes), 1000.0 + minutes)
        for minutes in range(1, 313)
    ]
    executor = _executor(tmp_path, curve=curve)

    anchors: list[datetime] = []
    for tick in range(6):
        now = NOW + timedelta(minutes=5 * tick)
        pnl, complete = executor.rolling_pnl_status(_Snap(2000.0), now)

        assert complete is True  # the full 24h window is always resolvable
        assert pnl is not None
        anchors.append(executor.last_rolling_anchor_ts)
        assert len(_read_curve(_curve_path(executor))) <= 60

    assert anchors[1] == NOW - WINDOW + timedelta(minutes=5)
    # The anchor advances on EVERY tick, never frozen at the first cutoff.
    for previous, current in zip(anchors, anchors[1:]):
        assert current > previous
        assert current - previous == timedelta(minutes=5)


def test_capped_curve_keeps_the_samples_around_the_cutoff(tmp_path, monkeypatch) -> None:
    # Direct assertion on the retained set: the anchor transition window
    # [cutoff - 1h, cutoff + 2h] survives the cap as a contiguous chain.
    monkeypatch.setattr(config, "EQUITY_CURVE_MAX_SAMPLES", 40)
    curve = [
        (NOW - timedelta(minutes=5 * minutes), 1000.0 + minutes)
        for minutes in range(1, 313)
    ]
    executor = _executor(tmp_path, curve=curve)

    executor.rolling_pnl_status(_Snap(2000.0), NOW)

    retained = {
        datetime.fromisoformat(sample["ts"]) for sample in _read_curve(_curve_path(executor))
    }
    cutoff = NOW - WINDOW
    transition = {
        cutoff + timedelta(minutes=5 * step) for step in range(-12, 25, 1)
    }
    assert transition <= retained
    assert NOW.isoformat() in {sample["ts"] for sample in _read_curve(_curve_path(executor))}


def test_truncated_tail_line_is_logged_and_ignored(tmp_path, capsys) -> None:
    path = str(tmp_path / "equity_curve.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": (NOW - WINDOW).isoformat(), "equity": 1000.0}) + "\n")
        fh.write('{"ts": "2026-06-01T14:0')  # killed mid-write

    executor = _executor(tmp_path, equity_curve_path=path, write_curve=False)
    pnl, complete = executor.rolling_pnl_status(_Snap(1050.0), NOW)

    assert pnl == pytest.approx(50.0)
    assert complete is True
    assert "corrupt equity-curve line" in capsys.readouterr().out


@pytest.mark.parametrize(
    "bad_line",
    [
        "not json at all",
        "[]",
        '{"equity": 1000.0}',
        '{"ts": "not-a-date", "equity": 1000.0}',
        '{"ts": "2026-05-31T15:00:00+00:00", "equity": "abc"}',
        '{"ts": "2026-05-31T15:00:00+00:00", "equity": null}',
        '{"ts": "2026-05-31T15:00:00+00:00", "equity": -10.0}',
        '{"ts": "2026-05-31T15:00:00+00:00", "equity": 0.0}',
        '{"ts": "2026-05-31T15:00:00+00:00", "equity": NaN}',
    ],
)
def test_corrupt_or_invalid_lines_never_crash(tmp_path, bad_line, capsys) -> None:
    path = str(tmp_path / "equity_curve.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(bad_line + "\n")
        fh.write(json.dumps({"ts": (NOW - WINDOW).isoformat(), "equity": 1000.0}) + "\n")

    executor = _executor(tmp_path, equity_curve_path=path, write_curve=False)

    pnl, complete = executor.rolling_pnl_status(_Snap(1100.0), NOW)

    assert pnl == pytest.approx(100.0)
    assert complete is True
    assert "ignoring" in capsys.readouterr().out


def test_duplicate_timestamps_last_wins(tmp_path) -> None:
    anchor_ts = NOW - WINDOW
    path = str(tmp_path / "equity_curve.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": anchor_ts.isoformat(), "equity": 900.0}) + "\n")
        fh.write(json.dumps({"ts": anchor_ts.isoformat(), "equity": 1000.0}) + "\n")

    executor = _executor(tmp_path, equity_curve_path=path, write_curve=False)

    pnl, _complete = executor.rolling_pnl_status(_Snap(1100.0), NOW)
    assert pnl == pytest.approx(100.0)  # last vintage of that timestamp wins


@pytest.mark.parametrize(
    ("equity", "pnl_known"),
    [
        (float("nan"), False),
        (None, False),
        (float("inf"), False),
        (0.0, True),  # a real (if catastrophic) equity reading
        (-50.0, True),
    ],
)
def test_invalid_current_equity_never_creates_a_sample(
    tmp_path, equity, pnl_known
) -> None:
    executor = _executor(tmp_path, curve=[(NOW - WINDOW, 1000.0)])

    pnl, _complete = executor.rolling_pnl_status(_Snap(equity), NOW)

    timestamps = [sample["ts"] for sample in _read_curve(_curve_path(executor))]
    assert NOW.isoformat() not in timestamps  # only equity > 0 is persisted
    if pnl_known:
        assert pnl is not None and math.isfinite(pnl)
    else:
        # Unknown equity => unknown PnL => new entries denied, never 0.0.
        assert pnl is None


def test_unwritable_curve_does_not_crash(tmp_path, monkeypatch, capsys) -> None:
    curve = [(NOW - WINDOW, 1000.0)]
    executor = _executor(tmp_path, curve=curve)
    before = _read_curve(_curve_path(executor))

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("src.tactical_executor.os.replace", _boom)

    pnl, complete = executor.rolling_pnl_status(_Snap(1050.0), NOW)

    assert (pnl, complete) == (pytest.approx(50.0), True)
    assert "failed to persist equity curve" in capsys.readouterr().out
    assert _read_curve(_curve_path(executor)) == before  # original intact


def test_unreadable_curve_returns_unknown(tmp_path, capsys) -> None:
    directory_as_file = tmp_path / "equity_curve.jsonl"
    directory_as_file.mkdir()
    executor = _executor(
        tmp_path, equity_curve_path=str(directory_as_file), write_curve=False
    )

    assert executor.rolling_pnl_status(_Snap(1000.0), NOW) == (None, False)
    assert "cannot read equity curve" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Clock handling / configuration
# ---------------------------------------------------------------------------

def test_clock_skew_backwards_uses_prior_anchor_and_non_negative_pnl_inputs(
    tmp_path,
) -> None:
    curve = [(NOW - timedelta(hours=24), 900.0), (NOW - timedelta(hours=1), 1000.0)]
    executor = _executor(tmp_path, curve=curve)

    skewed_now = NOW - timedelta(hours=3)
    pnl, complete = executor.rolling_pnl_status(_Snap(950.0), skewed_now)

    # Samples after the (skewed) clock are excluded; the older one anchors.
    assert pnl == pytest.approx(50.0)
    assert complete is False


def test_window_hours_is_configurable(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config, "ROLLING_PNL_WINDOW_HOURS", 2)
    curve = [(NOW - timedelta(hours=3), 900.0), (NOW - timedelta(hours=1), 1000.0)]
    executor = _executor(tmp_path, curve=curve)

    pnl, complete = executor.rolling_pnl_status(_Snap(950.0), NOW)

    assert pnl == pytest.approx(50.0)  # 950 - 900 anchor at/before now - 2h
    assert complete is True


def test_default_equity_curve_path_comes_from_config(tmp_path) -> None:
    # No path injected at all: the executor falls back to the config constant.
    executor = _executor(tmp_path, equity_curve_path=None, write_curve=False)
    assert executor.equity_curve_path == config.EQUITY_CURVE_PATH


def test_explicit_equity_curve_path_wins(tmp_path) -> None:
    custom = str(tmp_path / "custom_curve.jsonl")
    executor = _executor(tmp_path, equity_curve_path=custom, write_curve=False)
    assert executor.equity_curve_path == custom


def test_rolling_pnl_defaults_to_wall_clock(tmp_path) -> None:
    wall_now = datetime.now(timezone.utc)
    curve = [(wall_now - WINDOW, 900.0)]
    executor = _executor(tmp_path, curve=[(ts, eq) for ts, eq in curve])

    assert executor._rolling_pnl(_Snap(1000.0)) == pytest.approx(100.0)


def test_build_risk_metrics_passes_rolling_fields(tmp_path) -> None:
    curve = [(NOW - WINDOW, 1000.0)]
    broker = _Broker(equity=1040.0)
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    executor = _executor(tmp_path, curve=curve, risk=risk, broker=broker)

    metrics = executor.build_risk_metrics(_Snap(1040.0), [], now=NOW)

    assert metrics.rolling_24h_pnl == pytest.approx(40.0)
    assert metrics.rolling_window_complete is True


# ---------------------------------------------------------------------------
# SPEC-W1-10 F2: the executor PRODUCES ``risk_machine.equity_anchor``
#
# The persisted-anchor fallback was required and consumed, but nothing ever
# wrote it: ``models/risk_state.json`` always carried ``equity_anchor: null``,
# so losing ``equity_curve.jsonl`` permanently blinded the 24h window. These
# tests pin the producer side and the full delete-and-recover round trip.
# ---------------------------------------------------------------------------

def test_executor_populates_and_recovers_from_risk_state_equity_anchor_when_curve_deleted(
    tmp_path,
) -> None:
    curve_path = tmp_path / "equity_curve.jsonl"
    state_path = tmp_path / "risk_state.json"
    anchor_ts = NOW - WINDOW
    _write_curve(str(curve_path), [(anchor_ts, 1000.0)])

    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(state_path)
    )
    executor = _executor(
        tmp_path,
        curve=[(anchor_ts, 1000.0)],
        risk=risk,
        broker=_Broker(equity=1050.0),
        equity_curve_path=str(curve_path),
    )

    metrics = executor.build_risk_metrics(_Snap(1050.0), [], now=NOW)
    assert metrics.rolling_24h_pnl == pytest.approx(50.0)
    assert metrics.rolling_window_complete is True

    canonical_anchor = {
        "ts": anchor_ts.isoformat(),
        "equity": 1000.0,
        "window_complete": True,
    }
    # (a) the executor PUBLISHES the anchor it just used ...
    assert risk.equity_anchor == canonical_anchor
    # (b) ... and ``evaluate`` persists it to the risk state.
    risk.evaluate(metrics)
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["equity_anchor"] == canonical_anchor

    # (c) the equity curve is destroyed (deleted / tmp cleaner / disk reset).
    curve_path.unlink()

    # (d) a fresh process recovers the EXACT anchor + rolling PnL from the risk
    # state alone -- no 24h history loss, no fabricated ``None``/``0.0``.
    recovered_risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(state_path)
    )
    assert recovered_risk.equity_anchor == canonical_anchor
    recovered = _executor(
        tmp_path,
        risk=recovered_risk,
        broker=_Broker(equity=1050.0),
        equity_curve_path=str(curve_path),
        write_curve=False,
    )

    recovered_metrics = recovered.build_risk_metrics(_Snap(1050.0), [], now=NOW)

    assert recovered_metrics.rolling_24h_pnl == pytest.approx(50.0)
    assert recovered_metrics.rolling_window_complete is True
    assert recovered_risk.equity_anchor == canonical_anchor
    # The recovered window re-creates the curve file with the recovered anchor
    # RE-SEEDED alongside the current sample, so the next tick cannot regress
    # to a partial window (SPEC-W1-10 re-audit finding).
    assert _read_curve(str(curve_path)) == [
        {"ts": anchor_ts.isoformat(), "equity": 1000.0},
        {"ts": NOW.isoformat(), "equity": 1050.0},
    ]

    # (e) tick 2 of the SAME process, 5m later: the curve now holds only the
    # recovered anchor plus the previous sample. The anchor must still be the
    # recovered 24h boundary -> a full window, NOT the 5m-old sample.
    tick2 = NOW + timedelta(minutes=5)
    tick2_metrics = recovered.build_risk_metrics(_Snap(1060.0), [], now=tick2)

    assert tick2_metrics.rolling_24h_pnl == pytest.approx(60.0)  # 1060 - 1000
    assert tick2_metrics.rolling_window_complete is True
    assert recovered_risk.equity_anchor == canonical_anchor
    recovered_risk.evaluate(tick2_metrics)
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["equity_anchor"] == canonical_anchor
    assert _read_curve(str(curve_path)) == [
        {"ts": anchor_ts.isoformat(), "equity": 1000.0},
        {"ts": NOW.isoformat(), "equity": 1050.0},
        {"ts": tick2.isoformat(), "equity": 1060.0},
    ]

    # (f) yet another restart at +10m (fresh process objects, same disk state):
    # the recovered window must still be complete and anchored 24h back.
    tick3 = NOW + timedelta(minutes=10)
    restarted_risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(state_path)
    )
    assert restarted_risk.equity_anchor == canonical_anchor
    restarted = _executor(
        tmp_path,
        risk=restarted_risk,
        broker=_Broker(equity=1070.0),
        equity_curve_path=str(curve_path),
        write_curve=False,
    )
    tick3_metrics = restarted.build_risk_metrics(_Snap(1070.0), [], now=tick3)

    assert tick3_metrics.rolling_24h_pnl == pytest.approx(70.0)  # 1070 - 1000
    assert tick3_metrics.rolling_window_complete is True
    assert restarted_risk.equity_anchor == canonical_anchor
    assert _read_curve(str(curve_path)) == [
        {"ts": anchor_ts.isoformat(), "equity": 1000.0},
        {"ts": NOW.isoformat(), "equity": 1050.0},
        {"ts": tick2.isoformat(), "equity": 1060.0},
        {"ts": tick3.isoformat(), "equity": 1070.0},
    ]


def test_legacy_scalar_pair_equity_anchor_is_still_honoured(tmp_path) -> None:
    legacy_ts = NOW - timedelta(hours=26)
    risk = _RiskMachineDouble(
        equity_anchor={"anchor_ts": legacy_ts.isoformat(), "anchor_equity": 900.0}
    )
    executor = _executor(tmp_path, risk=risk)

    pnl, complete = executor.rolling_pnl_status(_Snap(1000.0), NOW)

    assert pnl == pytest.approx(100.0)
    assert complete is True
    # The rewrite is CANONICAL, so the next process parses the new schema.
    assert risk.equity_anchor == {
        "ts": legacy_ts.isoformat(),
        "equity": 900.0,
        "window_complete": True,
    }


def test_complete_flag_is_derived_from_the_anchor_timestamp(tmp_path) -> None:
    # A hand-edited/stale ``window_complete=False`` must not disguise a window
    # whose anchor already sits at/behind the 24h boundary.
    anchor_ts = NOW - timedelta(hours=25)
    risk = _RiskMachineDouble(
        equity_anchor={
            "ts": anchor_ts.isoformat(),
            "equity": 950.0,
            "window_complete": False,
        }
    )
    executor = _executor(tmp_path, risk=risk)

    pnl, complete = executor.rolling_pnl_status(_Snap(1000.0), NOW)

    assert pnl == pytest.approx(50.0)
    assert complete is True
    assert risk.equity_anchor["window_complete"] is True


def test_first_sample_seeds_an_incomplete_anchor_into_the_risk_state(tmp_path) -> None:
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(),
        state_path=str(tmp_path / "risk_state.json"),
    )
    executor = _executor(tmp_path, curve=[], risk=risk)

    # Tick 1: no history at all -> unknown PnL, but the first sample is recorded
    # as an explicitly INCOMPLETE anchor (never a fabricated 24h-ago one).
    assert executor.rolling_pnl_status(_Snap(1000.0), NOW) == (None, False)
    seeded_anchor = {
        "ts": NOW.isoformat(),
        "equity": 1000.0,
        "window_complete": False,
    }
    assert risk.equity_anchor == seeded_anchor

    risk.evaluate(executor.build_risk_metrics(_Snap(1000.0), [], now=NOW))

    persisted = json.loads(
        (tmp_path / "risk_state.json").read_text(encoding="utf-8")
    )
    assert persisted["equity_anchor"] == seeded_anchor
    # Tick 2 (one loop interval later) turns the seed into a real partial window.
    later = NOW + timedelta(minutes=5)
    executor.rolling_pnl_status(_Snap(1100.0), later)
    assert risk.equity_anchor == {"ts": NOW.isoformat(), "equity": 1000.0, "window_complete": False}


# ---------------------------------------------------------------------------
# Legacy engine (bot_state.json): the 24h boundary must never erase a breach
# ---------------------------------------------------------------------------

class _LegacySnapshot:
    """Minimal broker snapshot for ``execution._enforce_circuit_breaker``."""

    def __init__(self, equity, *, equity_ok: bool = True) -> None:
        self.equity = equity
        self.equity_ok = equity_ok
        self.positions_ok = True
        self.open_orders_ok = True
        self.positions: list = []
        self.open_orders: list = []


class _LegacyBroker:
    def __init__(self) -> None:
        self.cancel_all_called = 0

    def cancel_all_open_orders(self) -> None:
        self.cancel_all_called += 1


def _legacy_policy(**overrides) -> RiskPolicy:
    data = dict(
        profile="test",
        max_position_pct=None,
        max_gross_exposure_pct=None,
        daily_loss_pct=None,
        max_position_size_abs=5.0,
        daily_loss_limit_abs=50.0,
        max_open_positions=3,
    )
    data.update(overrides)
    return RiskPolicy(**data)


def _write_legacy_anchor(tmp_path, *, age: timedelta, equity: float):
    """Fixture in the shape an older deployment (or a test) leaves on disk."""
    now = datetime.now(timezone.utc)
    (tmp_path / "bot_state.json").write_text(
        json.dumps(
            {
                "anchor_ts": (now - age).isoformat(),
                "anchor_equity": float(equity),
            }
        ),
        encoding="utf-8",
    )
    return now


def test_legacy_stale_25h_anchor_breach_trips_before_reset(tmp_path, monkeypatch) -> None:
    """SPEC-W1-10 reviewer finding 1: rotating the anchor first hid the breach.

    With a 25h-old ``1000`` anchor and equity ``900`` the true 24h PnL is
    ``-100``. The legacy engine used to reset the anchor to ``900`` *before*
    comparing, compute ``PnL = 0`` and keep trading straight through a real
    breach at the window boundary.
    """
    from src import execution, guardrails

    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    now = _write_legacy_anchor(tmp_path, age=timedelta(hours=25), equity=1000.0)

    # A scalar anchor older than the window IS the nearest-earlier 24h anchor:
    # the window is complete, not a fresh one.
    assert guardrails.load_equity_window(now=now) == (1000.0, True)

    with pytest.raises(SystemExit) as legacy_exit:
        guardrails.check_circuit_breaker(900.0, loss_limit=-50.0, now=now)

    assert legacy_exit.value.code == 1
    # The breach fired BEFORE any rotation: the persisted anchor is untouched.
    persisted = json.loads((tmp_path / "bot_state.json").read_text(encoding="utf-8"))
    assert persisted["anchor_equity"] == pytest.approx(1000.0)
    assert guardrails.load_equity_window(now=now) == (1000.0, True)

    # Same ordering guarantee on the hardened per-pass entry point.
    broker = _LegacyBroker()
    with pytest.raises(SystemExit) as hardened_exit:
        execution._enforce_circuit_breaker(
            broker, _legacy_policy(), _LegacySnapshot(900.0)
        )

    assert hardened_exit.value.code == 1
    assert broker.cancel_all_called == 1
    persisted = json.loads((tmp_path / "bot_state.json").read_text(encoding="utf-8"))
    assert persisted["anchor_equity"] == pytest.approx(1000.0)
    assert "equity_samples" not in persisted  # no sample was appended
