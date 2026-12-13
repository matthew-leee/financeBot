"""SPEC-W1-10 (P0-C): risk guardrails must fail CLOSED, never open.

Invariants under test:

* I1 -- no code path maps a corrupt risk state to ``NORMAL``/``FREEZE``/``REDUCE``;
  only ``KILL_PROCESS``.
* I5 -- unknown order count / API error rate cannot look healthy.
* I6 -- risk-state writes are atomic (temp file + fsync + ``os.replace``) and a
  corrupt file is never overwritten (forensics preserved).
* Unknown/absent rolling 24h PnL and incomplete rolling windows deny new entries.
"""

from __future__ import annotations

import builtins
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

import config
import src.guardrails as guardrails
from src.guardrails import (
    RISK_STATE_SCHEMA_VERSION,
    RiskLimits,
    RiskMetrics,
    RiskState,
    RiskStateFileError,
    RiskStateMachine,
    load_risk_state_file,
)


def _limits() -> RiskLimits:
    return RiskLimits.from_config()


def _machine(tmp_path, name: str = "risk_state.json") -> RiskStateMachine:
    return RiskStateMachine(limits=_limits(), state_path=str(tmp_path / name))


def _metrics(**overrides) -> RiskMetrics:
    base = dict(
        as_of=datetime(2026, 6, 1, tzinfo=timezone.utc),
        equity=1000.0,
        high_watermark_equity=1000.0,
        rolling_24h_pnl=0.0,
        drawdown=0.0,
        gross_exposure=0.5,
        net_exposure=0.3,
        largest_symbol_weight=0.1,
        data_staleness_seconds=0,
        major_reconciliation_breaks=0,
        open_order_count=0,
        api_error_rate=0.0,
        model_artifacts_valid=True,
        broker_available=True,
        positions_open=True,
    )
    base.update(overrides)
    return RiskMetrics(**base)


def _write_state(tmp_path, payload, name: str = "risk_state.json"):
    path = tmp_path / name
    path.write_text(
        payload if isinstance(payload, str) else json.dumps(payload),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# Corrupt / hostile persisted state -> KILL_PROCESS
# ---------------------------------------------------------------------------

def test_corrupt_json_loads_kill_process(tmp_path):
    path = _write_state(tmp_path, '{"state": "NORMAL", "high_watermark_equ')
    before = path.read_text(encoding="utf-8")

    machine = _machine(tmp_path)

    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True
    decision = machine.evaluate(_metrics())
    assert decision.state is RiskState.KILL_PROCESS
    assert decision.kill_process is True
    assert decision.allow_new_entries is False
    # The corrupt artifact is preserved byte-for-byte for forensics.
    assert path.read_text(encoding="utf-8") == before


def test_unknown_state_enum_loads_kill_process(tmp_path):
    _write_state(tmp_path, {"state": "BANANA"})
    machine = _machine(tmp_path)
    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True
    assert machine.evaluate(_metrics()).kill_process is True


def test_non_object_state_payload_loads_kill_process(tmp_path):
    _write_state(tmp_path, '["NORMAL"]')
    machine = _machine(tmp_path)
    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True


def test_unreadable_state_file_loads_kill_process(tmp_path, monkeypatch):
    path = _write_state(tmp_path, {"state": "NORMAL"})

    if os.geteuid() != 0:
        os.chmod(path, 0o000)
        try:
            machine = _machine(tmp_path)
        finally:
            os.chmod(path, 0o600)
        assert machine.state is RiskState.KILL_PROCESS
        assert machine._state_corrupt is True
        return

    # Running as root: chmod cannot deny access, so simulate the exact
    # OS-level EACCES a non-root operator would hit.
    real_open = builtins.open

    def _deny(file, *args, **kwargs):
        if os.fspath(file) == str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(file, *args, **kwargs)

    limits = _limits()
    monkeypatch.setattr(builtins, "open", _deny)
    machine = RiskStateMachine(limits=limits, state_path=str(path))
    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True


def test_state_path_is_directory_loads_kill_process(tmp_path):
    directory = tmp_path / "risk_state.json"
    directory.mkdir()
    machine = _machine(tmp_path)
    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True


def test_negative_high_watermark_loads_kill_process(tmp_path):
    _write_state(
        tmp_path,
        {"state": "NORMAL", "high_watermark_equity": -1.0},
    )
    machine = _machine(tmp_path)
    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True
    assert machine.high_watermark_equity is None


@pytest.mark.parametrize(
    "raw",
    [
        '{"state": "NORMAL", "high_watermark_equity": NaN}',
        '{"state": "NORMAL", "high_watermark_equity": Infinity}',
        '{"state": "NORMAL", "high_watermark_equity": -Infinity}',
        '{"state": "NORMAL", "high_watermark_equity": "not-a-number"}',
        '{"state": "NORMAL", "high_watermark_equity": []}',
    ],
)
def test_non_finite_high_watermark_loads_kill_process(tmp_path, raw):
    _write_state(tmp_path, raw)
    machine = _machine(tmp_path)
    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True


def test_invalid_breaker_quarantine_timestamp_loads_kill_process(tmp_path):
    _write_state(
        tmp_path,
        {
            "state": "NORMAL",
            "breaker": {"trip_count": 1, "quarantine_until": "not-a-timestamp"},
        },
    )
    machine = _machine(tmp_path)
    assert machine.state is RiskState.KILL_PROCESS
    assert machine._state_corrupt is True


def test_valid_legacy_state_still_loads(tmp_path):
    _write_state(
        tmp_path,
        {"state": "FREEZE_NEW_ENTRIES", "high_watermark_equity": 24750.0},
    )
    machine = _machine(tmp_path)
    assert machine.state is RiskState.FREEZE_NEW_ENTRIES
    assert machine._state_corrupt is False
    assert machine.high_watermark_equity == pytest.approx(24750.0)


def test_corrupt_state_is_never_overwritten_by_save(tmp_path, capsys):
    path = _write_state(tmp_path, "{ this is not json")
    before = path.read_bytes()

    machine = _machine(tmp_path)
    assert machine._state_corrupt is True
    machine._save()

    assert path.read_bytes() == before
    out = capsys.readouterr().out
    assert "CORRUPT RISK STATE" in out
    assert "refusing to overwrite corrupt risk state" in out
    assert [
        p.name for p in tmp_path.iterdir() if p.name.startswith("risk_state")
    ] == ["risk_state.json"]


def test_load_risk_state_file_is_strict(tmp_path):
    path = _write_state(tmp_path, '{"state": "NORMAL", "high_watermark_equity": NaN}')
    with pytest.raises(RiskStateFileError):
        load_risk_state_file(path)
    with pytest.raises(RiskStateFileError):
        load_risk_state_file(tmp_path / "missing.json")


# ---------------------------------------------------------------------------
# I6: atomic, durable writes with schema_version 2
# ---------------------------------------------------------------------------

def test_state_write_is_atomic(tmp_path, monkeypatch):
    machine = _machine(tmp_path)
    machine.evaluate(_metrics())
    path = tmp_path / "risk_state.json"
    before = path.read_text(encoding="utf-8")
    assert json.loads(before)["schema_version"] == RISK_STATE_SCHEMA_VERSION

    calls: list[tuple[str, str]] = []

    def _failing_replace(src, dst):
        calls.append((str(src), str(dst)))
        raise OSError("simulated kill -9 before replace")

    monkeypatch.setattr(os, "replace", _failing_replace)
    decision = machine.evaluate(_metrics(drawdown=config.RISK_WARN_DRAWDOWN - 0.001))

    assert decision.state is RiskState.FREEZE_NEW_ENTRIES
    assert calls, "risk state must be written through os.replace"
    src, dst = calls[0]
    assert dst == str(path)
    assert src != dst
    assert os.path.dirname(src) == os.path.dirname(str(path))
    assert os.path.basename(src).startswith("risk_state.json.tmp.")
    # No partial JSON: the previous, complete file is byte-identical.
    assert path.read_text(encoding="utf-8") == before
    # The failed temp file is cleaned up, not left behind.
    assert [
        p.name for p in tmp_path.iterdir() if p.name.startswith("risk_state")
    ] == ["risk_state.json"]


def test_state_write_flushes_and_fsyncs_before_replace(tmp_path, monkeypatch):
    machine = _machine(tmp_path)
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def _fsync(fd):
        events.append("fsync")
        return real_fsync(fd)

    def _replace(src, dst):
        events.append("replace")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", _fsync)
    monkeypatch.setattr(os, "replace", _replace)

    machine.evaluate(_metrics())

    assert events == ["fsync", "replace"]
    assert not [p for p in tmp_path.iterdir() if ".tmp." in p.name]


def test_state_payload_persists_anchor_breaker_and_schema(tmp_path):
    # Canonical ``{ts, equity, window_complete}`` schema: the shape
    # ``TacticalExecutor`` writes and the only one the 24h window can be
    # recovered from after ``equity_curve.jsonl`` is lost (SPEC-W1-10 F2).
    anchor = {
        "ts": "2026-10-25T13:00:00+00:00",
        "equity": 25000.0,
        "window_complete": True,
    }
    breaker = {
        "tripped_at": "2026-10-26T13:00:00+00:00",
        "trip_count": 2,
        "last_pnl": -1502.0,
        "last_limit": -750.0,
        "quarantine_until": "2026-11-03T13:00:00+00:00",
        "step_down_profile": "soak",
        "trip_reason": "rolling 24h PnL -1502.00 breached the -750.00 limit",
    }
    path = _write_state(
        tmp_path,
        {
            "state": "FREEZE_NEW_ENTRIES",
            "high_watermark_equity": 24750.0,
            "last_change_ts": "2026-10-26T13:00:00+00:00",
            "schema_version": 2,
            "equity_anchor": anchor,
            "breaker": breaker,
        },
    )

    machine = _machine(tmp_path)
    assert machine.state is RiskState.FREEZE_NEW_ENTRIES
    assert machine.equity_anchor == anchor
    assert machine.breaker == breaker

    machine.evaluate(_metrics(drawdown=config.RISK_REDUCE_DRAWDOWN - 0.001))

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema_version"] == RISK_STATE_SCHEMA_VERSION
    assert data["equity_anchor"] == anchor
    assert data["breaker"] == breaker
    assert data["state"] == machine.state.value
    assert data["high_watermark_equity"] == pytest.approx(machine.high_watermark_equity)


# ---------------------------------------------------------------------------
# I5: unknown telemetry denies new entries (never NORMAL)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("overrides", "reason_fragment"),
    [
        ({"rolling_24h_pnl": None}, "rolling 24h PnL unknown"),
        ({"rolling_24h_pnl": float("nan")}, "rolling 24h PnL unknown"),
        ({"rolling_24h_pnl": float("inf")}, "rolling 24h PnL unknown"),
        ({"rolling_24h_pnl": float("-inf")}, "rolling 24h PnL unknown"),
        ({"rolling_window_complete": False}, "rolling 24h window incomplete"),
        ({"open_order_count": -1}, "open order count unknown"),
        (
            {"api_error_rate": 1.0, "positions_open": False},
            "api error rate unknown/critical",
        ),
        (
            {"api_error_rate": float("nan"), "positions_open": False},
            "api error rate unknown/critical",
        ),
    ],
)
def test_unknown_inputs_deny_new_entries(tmp_path, overrides, reason_fragment):
    machine = _machine(tmp_path)
    decision = machine.evaluate(_metrics(**overrides))

    # "At least FREEZE": an unknown input may escalate further (e.g. an
    # unknown API error rate while positions are open liquidates), never less.
    assert decision.state is not RiskState.NORMAL
    assert guardrails._severity_index(decision.state) >= guardrails._severity_index(
        RiskState.FREEZE_NEW_ENTRIES
    )
    assert decision.allow_new_entries is False
    assert decision.allow_increase_exposure is False
    assert decision.allow_reduce_exposure is True
    assert reason_fragment in decision.reason
    # Explicitly blocked, not merely "not allowed by omission".
    assert machine.is_order_allowed(
        state=decision.state,
        current_weight=0.1,
        target_weight_after=0.2,
        side="buy",
        reduce_only=False,
    ) is False


def test_fail_closed_still_escalates_on_drawdown(tmp_path):
    """Unknown PnL is a FREEZE floor, not a ceiling: worse signals still kill."""
    machine = _machine(tmp_path)
    decision = machine.evaluate(
        _metrics(rolling_24h_pnl=None, drawdown=config.RISK_KILL_DRAWDOWN - 0.001)
    )
    assert decision.state is RiskState.KILL_PROCESS
    assert decision.kill_process is True


def test_known_complete_window_still_trades(tmp_path):
    """Guard against over-blocking: full, finite telemetry stays NORMAL."""
    machine = _machine(tmp_path)
    decision = machine.evaluate(_metrics(rolling_24h_pnl=12.5, rolling_window_complete=True))
    assert decision.state is RiskState.NORMAL
    assert decision.allow_new_entries is True
    assert decision.reason == "all clear"


# ---------------------------------------------------------------------------
# SPEC-W1-10 reviewer finding 2: unknown PnL/equity => HALT_TRADING, never NORMAL
# ---------------------------------------------------------------------------

def test_halt_trading_alias_is_a_liquidate_only_posture():
    """``RiskState.HALT_TRADING`` exists and denies all new/increased exposure."""
    assert RiskState.HALT_TRADING is RiskState.LIQUIDATE_ONLY
    assert RiskState.HALT_TRADING.value == "LIQUIDATE_ONLY"


def test_unknown_pnl_and_equity_halts_trading(tmp_path):
    """A loss limit that cannot be evaluated at all is a halt, not a warning."""
    for unevaluable in (
        _metrics(
            rolling_24h_pnl=None,
            equity=0.0,
            high_watermark_equity=0.0,
            drawdown=0.0,
        ),
        _metrics(
            rolling_24h_pnl=float("nan"),
            equity=float("nan"),
            high_watermark_equity=0.0,
            drawdown=0.0,
        ),
    ):
        machine = _machine(tmp_path, name=f"risk_{unevaluable.equity!r}.json")
        decision = machine.evaluate(unevaluable)

        assert decision.state is RiskState.HALT_TRADING
        assert decision.allow_new_entries is False
        assert decision.allow_increase_exposure is False
        assert decision.allow_reduce_exposure is True
        assert "HALT_TRADING" in decision.reason
        assert "loss limit cannot be evaluated" in decision.reason
        assert machine.is_order_allowed(
            state=decision.state,
            current_weight=0.1,
            target_weight_after=0.2,
            side="buy",
            reduce_only=False,
        ) is False


def test_unknown_pnl_with_known_equity_freezes_new_entries(tmp_path):
    """With equity known the limit is *partially* evaluable: freeze, not halt."""
    machine = _machine(tmp_path)
    decision = machine.evaluate(_metrics(rolling_24h_pnl=None, equity=1000.0))

    assert decision.state is RiskState.FREEZE_NEW_ENTRIES
    assert decision.reason == (
        "HALT_TRADING (freeze new entries): rolling 24h PnL unknown"
    )
    assert decision.allow_new_entries is False
    assert decision.allow_reduce_exposure is True


# ---------------------------------------------------------------------------
# SPEC-W1-10 reviewer finding 1/5: the legacy per-pass 24h window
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


def _legacy_policy(**overrides) -> guardrails.RiskPolicy:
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
    return guardrails.RiskPolicy(**data)
