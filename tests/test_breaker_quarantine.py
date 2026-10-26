"""SPEC-W1-14: durable circuit-breaker quarantine / step-down policy.

The defect this suite locks down is the 2026-10-14 restart loop: the breaker
cancelled orders, logged, and ``sys.exit(1)``'d with **no persisted trip state**,
so ``Restart=on-failure`` re-armed ``growth_live`` (override flag in
``/etc/financebot.env``) on every boot and re-tripped 5 times at -$1,502 against a
-$750 limit.

Invariants under test (from the spec):

* I1 -- the trip is durable (``fsync`` + atomic ``os.replace``) *before* exit.
* I2 -- a restart loop cannot re-arm ``growth_live``/``small_live`` during a
  quarantine, even with ``FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true``.
* I3 -- escalation 24h -> 48h -> 96h -> ... (cap 7d); the ladder only resets via a
  valid operator clear file or a full clean window.
* I4 -- a quarantined start never returns ``NORMAL``; expiry returns
  ``FREEZE_NEW_ENTRIES``.
* I5 -- the persisted trip keeps the PnL and the limit that fired (forensics).
* I6 -- one trip per trip event inside a process, but sequential trips increment.

Negative/adversarial behaviour covered here as well: wall-clock rollback (NTP),
a torn/truncated temp file, a corrupt risk state, a rejected operator clear file
(missing/invalid timestamp, empty operator/reason, stale clear), and an
``os.replace`` failure mid-trip.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
import src.guardrails as guardrails
from src import execution
from src.guardrails import (
    ALLOW_UNEARNED_PROMOTION_ENV,
    BREAKER_STEP_DOWN_PROFILE,
    PromotionEvidenceError,
    RiskLimits,
    RiskState,
    RiskStateMachine,
    breaker_quarantine_seconds,
    load_breaker_status,
    persist_breaker_trip,
    resolve_risk_policy,
    verify_promotion_evidence,
)

_RISK_ENV = (
    "FINANCEBOT_RISK_PROFILE",
    "FINANCEBOT_MAX_POSITION_PCT",
    "FINANCEBOT_MAX_GROSS_EXPOSURE_PCT",
    "FINANCEBOT_DAILY_LOSS_LIMIT_PCT",
    "FINANCEBOT_MAX_POSITION_SIZE_ABS",
    "FINANCEBOT_DAILY_LOSS_LIMIT_ABS",
    "FINANCEBOT_MAX_OPEN_POSITIONS",
    ALLOW_UNEARNED_PROMOTION_ENV,
)

DAY = 24 * 3600


@pytest.fixture(autouse=True)
def _isolated_breaker_paths(tmp_path, monkeypatch):
    """Per-test risk state, companion latch AND operator clear file.

    ``tests/conftest.py`` already redirects ``RISK_STATE_PATH`` but not
    ``BREAKER_TRIP_RESET_PATH`` / ``BREAKER_STATE_PATH``, so the clear-file and
    latch isolation are owned here.
    """
    monkeypatch.setattr(config, "RISK_STATE_PATH", str(tmp_path / "risk_state.json"))
    monkeypatch.setattr(config, "BREAKER_STATE_PATH", str(tmp_path / "breaker_state.json"))
    monkeypatch.setattr(
        config, "BREAKER_TRIP_RESET_PATH", str(tmp_path / "breaker_clear.json")
    )
    for name in _RISK_ENV:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _limits() -> RiskLimits:
    return RiskLimits.from_config()


def _state_path() -> Path:
    return Path(config.RISK_STATE_PATH)


def _latch_path() -> Path:
    return Path(config.BREAKER_STATE_PATH)


def _clear_path() -> Path:
    return Path(config.BREAKER_TRIP_RESET_PATH)


def _machine() -> RiskStateMachine:
    return RiskStateMachine(limits=_limits(), state_path=str(_state_path()))


def _trip(
    at: datetime | None = None,
    *,
    pnl: float = -1502.0,
    limit: float = -750.0,
    machine: RiskStateMachine | None = None,
) -> dict:
    target = machine or _machine()
    return target.record_breaker_trip(
        now=at or datetime.now(timezone.utc), pnl=pnl, limit=limit
    )


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _read_state() -> dict:
    return json.loads(_state_path().read_text(encoding="utf-8"))


def _read_latch() -> dict:
    return json.loads(_latch_path().read_text(encoding="utf-8"))


def _write_clear(payload, *, raw: bool = False) -> None:
    text = payload if raw else json.dumps(payload)
    _clear_path().write_text(text, encoding="utf-8")


class _FakeBroker:
    def __init__(self) -> None:
        self.cancel_all_called = 0

    def cancel_all_open_orders(self) -> None:
        self.cancel_all_called += 1


class _Snapshot:
    def __init__(self, equity: float) -> None:
        self.equity_ok = True
        self.equity = equity


# ---------------------------------------------------------------------------
# I1 / I5: the trip is persisted (fsync + os.replace) BEFORE the exit
# ---------------------------------------------------------------------------

def test_trip_persists_before_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    guardrails.record_equity_anchor(10_000.0)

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

    observed: dict = {}

    def _fake_exit(code):
        path = _state_path()
        observed["code"] = code
        observed["exists"] = path.exists()
        observed["payload"] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        observed["events"] = list(events)
        raise SystemExit(code)

    monkeypatch.setattr(sys, "exit", _fake_exit)

    broker = _FakeBroker()
    policy = guardrails._RISK_PROFILES["research"]  # -$10 daily limit, no pct
    with pytest.raises(SystemExit) as exc:
        execution._enforce_circuit_breaker(broker, policy, _Snapshot(9_000.0))

    assert exc.value.code == 1
    # The trip was already on disk at the moment of exit (I1) -- not after it.
    assert observed["code"] == 1
    assert observed["exists"] is True
    assert observed["events"][-2:] == ["fsync", "replace"]

    payload = observed["payload"]
    assert payload["schema_version"] == 2
    assert payload["state"] == "KILL_PROCESS"

    breaker = payload["breaker"]
    pnl = 9_000.0 - 10_000.0
    assert breaker["trip_count"] == 1
    assert breaker["last_pnl"] == pytest.approx(pnl)  # I5: what fired, survives
    assert breaker["last_limit"] == pytest.approx(-10.0)
    assert breaker["step_down_profile"] == BREAKER_STEP_DOWN_PROFILE == "soak"
    tripped_at = datetime.fromisoformat(breaker["tripped_at"])
    quarantine_until = datetime.fromisoformat(breaker["quarantine_until"])
    assert quarantine_until - tripped_at == timedelta(seconds=DAY)
    assert datetime.fromisoformat(breaker["last_trip_window_start"]) == tripped_at
    assert broker.cancel_all_called == 1

    # No torn temp file survives a completed trip.
    assert not list(tmp_path.glob("risk_state.json.tmp.*"))


def test_legacy_check_circuit_breaker_persists_trip(tmp_path, monkeypatch):
    """The legacy guardrail entry point must also leave a durable quarantine."""
    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    guardrails.record_equity_anchor(1_000.0)

    with pytest.raises(SystemExit) as exc:
        guardrails.check_circuit_breaker(900.0, loss_limit=-10.0)

    assert exc.value.code == 1
    payload = _read_state()
    assert payload["state"] == "KILL_PROCESS"
    assert payload["breaker"]["trip_count"] == 1
    assert payload["breaker"]["last_pnl"] == pytest.approx(-100.0)
    assert payload["breaker"]["last_limit"] == pytest.approx(-10.0)


def test_kill_with_unknown_rolling_pnl_persists_none_not_zero_and_retains_reason():
    """F3: an unknown 24h PnL is persisted as ``null``, never fabricated ``0.0``.

    Drawdown / model-artifact / broker-down kills fire without a usable rolling
    24h PnL. Coercing ``None`` to ``0.0`` rewrote the forensics into "the
    account was flat", destroying the only clue an operator has after a restart
    loop. The kill reason is persisted alongside it (``trip_reason``).
    """
    reason = "model artifacts invalid during live trading"

    breaker = _machine().record_breaker_trip(
        now=datetime.now(timezone.utc), pnl=None, limit=-750.0, trip_reason=reason
    )

    assert breaker["last_pnl"] is None
    assert breaker["trip_reason"] == reason

    # Both durable copies keep the honest ``null`` + the reason.
    for payload in (_read_state(), _read_latch()):
        assert payload["breaker"]["last_pnl"] is None
        assert payload["breaker"]["last_pnl"] != 0.0
        assert payload["breaker"]["trip_reason"] == reason

    # A restart re-reads ``null`` (never coerced) and still knows why it tripped.
    reloaded = _machine()
    assert reloaded.breaker["last_pnl"] is None
    assert reloaded.breaker["trip_reason"] == reason
    status = reloaded.breaker_status()
    assert status["last_pnl"] is None
    assert status["trip_reason"] == reason
    assert status["quarantined"] is True


def test_record_breaker_trip_is_idempotent_within_a_process():
    """I6: the same trip event never inflates the ladder twice."""
    machine = _machine()
    trip_at = datetime.now(timezone.utc)

    first = machine.record_breaker_trip(now=trip_at, pnl=-1502.0, limit=-750.0)
    second = machine.record_breaker_trip(now=trip_at, pnl=-1502.0, limit=-750.0)

    assert first["trip_count"] == 1
    assert second["trip_count"] == 1
    assert _read_state()["breaker"]["trip_count"] == 1

    # A "restart" (fresh instance, same file) is a new trip event -> increments.
    restarted = _machine().record_breaker_trip(
        now=trip_at + timedelta(minutes=1), pnl=-900.0, limit=-750.0
    )
    assert restarted["trip_count"] == 2


# ---------------------------------------------------------------------------
# I2: a restart loop cannot re-arm growth_live / small_live
# ---------------------------------------------------------------------------

def test_crash_loop_cannot_rearm_growth_live(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "growth_live")
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")

    base = datetime.now(timezone.utc)
    outcomes: list[tuple[str, object]] = []

    for i in range(5):
        trip_at = base + timedelta(minutes=10 * i)
        breaker = persist_breaker_trip(pnl=-1502.0, limit=-750.0, now=trip_at)
        assert breaker["trip_count"] == i + 1

        # "restart": resolve the policy exactly like run()/_gate_legacy_profile()
        try:
            policy = resolve_risk_policy(now=trip_at + timedelta(minutes=1))
        except SystemExit as exc:
            outcomes.append(("exit", exc.code))
            continue
        outcomes.append(("policy", policy.profile))
        # I2: never the requested live profile, always the soak step-down.
        assert policy.profile != "growth_live"
        assert policy.profile == BREAKER_STEP_DOWN_PROFILE

    assert [kind for kind, _ in outcomes] == [
        "policy",
        "policy",
        "exit",
        "exit",
        "exit",
    ]
    assert all(value != "growth_live" for kind, value in outcomes if kind == "policy")
    assert [value for kind, value in outcomes if kind == "exit"] == [1, 1, 1]


def test_override_flag_does_not_bypass_quarantine(monkeypatch, tmp_path):
    trip_at = datetime.now(timezone.utc)
    _trip(trip_at)
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")

    with pytest.raises(PromotionEvidenceError) as exc:
        verify_promotion_evidence(
            "growth_live", accounting_db_path=str(tmp_path / "no-ledger.db")
        )
    message = str(exc.value)
    assert "QUARANTINE active" in message
    assert "does NOT bypass" in message
    assert "IGNORED" in message
    assert "trip_count=1" in message

    # And the boot gate still steps the profile down (soak sizing, not growth).
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "growth_live")
    policy = resolve_risk_policy(now=trip_at + timedelta(hours=1))
    assert policy.profile == BREAKER_STEP_DOWN_PROFILE
    assert policy.max_position_size_abs == 5.00
    assert policy.daily_loss_limit_abs == 10.00

    # small_live is stepped down too; it can never be re-armed while quarantined.
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "small_live")
    assert resolve_risk_policy(now=trip_at + timedelta(hours=1)).profile == "soak"


# ---------------------------------------------------------------------------
# I3: escalation ladder and the cap
# ---------------------------------------------------------------------------

def test_quarantine_escalates_and_caps():
    assert breaker_quarantine_seconds(1) == DAY
    assert breaker_quarantine_seconds(2) == 2 * DAY
    assert breaker_quarantine_seconds(3) == 4 * DAY
    assert breaker_quarantine_seconds(4) == 7 * DAY  # cap
    assert breaker_quarantine_seconds(9) == 7 * DAY
    assert breaker_quarantine_seconds(10**6) == 7 * DAY  # saturates, never raises

    base = datetime.now(timezone.utc)
    expected = {
        1: 24 * 3600,
        2: 48 * 3600,
        3: 96 * 3600,
        9: 7 * DAY,
    }
    for count in range(1, 10):
        trip_at = base + timedelta(minutes=count)
        breaker = _trip(trip_at)
        assert breaker["trip_count"] == count
        quarantine_until = datetime.fromisoformat(breaker["quarantine_until"])
        assert quarantine_until - trip_at == timedelta(
            seconds=expected.get(count, 7 * DAY)
        )
        on_disk = _read_state()["breaker"]
        assert on_disk == breaker
        assert _read_state()["state"] == "KILL_PROCESS"


def test_clean_window_resets_the_ladder(tmp_path, monkeypatch):
    """A full clean window (no trip) starts again at the first rung."""
    # Shrink the window so the test stays fast; production is 7 days.
    monkeypatch.setattr(config, "BREAKER_QUARANTINE_SECONDS", 10)
    monkeypatch.setattr(config, "BREAKER_QUARANTINE_MULTIPLIER", 2.0)
    monkeypatch.setattr(config, "BREAKER_QUARANTINE_MAX_SECONDS", 40)

    base = datetime.now(timezone.utc)
    _trip(base)
    _trip(base + timedelta(seconds=1))
    assert _read_state()["breaker"]["trip_count"] == 2

    # 41s after the last trip: past the cap window, so the ladder restarts.
    stale = base + timedelta(seconds=100)
    breaker = _trip(stale)
    assert breaker["trip_count"] == 1
    assert datetime.fromisoformat(breaker["quarantine_until"]) - stale == timedelta(
        seconds=10
    )


def test_boot_during_quarantine_stays_kill_process():
    trip_at = datetime.now(timezone.utc)
    _trip(trip_at)
    during = trip_at + timedelta(hours=1)

    status = load_breaker_status(now=during, clear_path=str(_clear_path()))
    assert status["quarantined"] is True
    assert status["kill_process"] is True
    assert status["state"] == "KILL_PROCESS"
    assert status["step_down_profile"] == "soak"
    assert status["trip_count"] == 1
    assert _read_state()["state"] == "KILL_PROCESS"

    # Already-soaked profiles boot, but the persisted state stays KILL_PROCESS.
    import os as _os

    _os.environ["FINANCEBOT_RISK_PROFILE"] = "soak"
    try:
        policy = resolve_risk_policy(now=during)
    finally:
        del _os.environ["FINANCEBOT_RISK_PROFILE"]
    assert policy.profile == "soak"
    assert _read_state()["state"] == "KILL_PROCESS"

    # A hand-edited softer state cannot dodge the quarantine: it is escalated.
    state = _read_state()
    state["state"] = "FREEZE_NEW_ENTRIES"
    _state_path().write_text(json.dumps(state, indent=2), encoding="utf-8")

    status = load_breaker_status(now=during, clear_path=str(_clear_path()))
    assert status["quarantined"] is True
    assert status["state"] == "KILL_PROCESS"
    assert _read_state()["state"] == "KILL_PROCESS"


# ---------------------------------------------------------------------------
# I3: >= 3 trips require an explicit operator clear
# ---------------------------------------------------------------------------

def test_operator_clear_file_required_after_three_trips(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "soak")
    base = datetime.now(timezone.utc)
    for i in range(3):
        _trip(base + timedelta(minutes=i))

    now = base + timedelta(minutes=5)
    status = load_breaker_status(now=now, clear_path=str(_clear_path()))
    assert status["requires_operator_clear"] is True
    assert status["trip_count"] == 3
    assert status["state"] == "KILL_PROCESS"

    # No clear file => refuse to start, even for soak.
    with pytest.raises(SystemExit) as exc:
        resolve_risk_policy(now=now)
    assert exc.value.code == 1

    # A valid clear file resets the ladder into FREEZE_NEW_ENTRIES (never NORMAL).
    _write_clear(
        {
            "cleared_at": _iso(base + timedelta(minutes=6)),
            "operator": "alice",
            "reason": "reviewed the -1502 trip, resized to soak, paper only",
        }
    )
    policy = resolve_risk_policy(now=now)
    assert policy.profile == "soak"

    status = load_breaker_status(now=now, clear_path=str(_clear_path()))
    assert status["cleared"] is True
    assert status["requires_operator_clear"] is False
    assert status["quarantined"] is False
    assert status["trip_count"] == 0

    on_disk = _read_state()
    assert on_disk["state"] == "FREEZE_NEW_ENTRIES"
    assert on_disk["schema_version"] == 2
    assert on_disk["breaker"]["trip_count"] == 0
    assert on_disk["breaker"]["quarantine_until"] is None
    assert on_disk["breaker"]["cleared_by"] == "alice"
    assert on_disk["breaker"]["last_pnl"] == pytest.approx(-1502.0)

    # The stale clear file no longer covers a NEW trip, and trip 1 starts the
    # ladder again (the clear reset it) at 24h -- never back at trip_count 4.
    breaker = _trip(now + timedelta(minutes=10))
    assert breaker["trip_count"] == 1
    assert datetime.fromisoformat(breaker["quarantine_until"]) - (
        now + timedelta(minutes=10)
    ) == timedelta(seconds=DAY)
    status = load_breaker_status(
        now=now + timedelta(minutes=11), clear_path=str(_clear_path())
    )
    assert status["cleared"] is False
    assert status["clear_stale"] is True
    assert status["quarantined"] is True


# ---------------------------------------------------------------------------
# I4: expiry -> FREEZE_NEW_ENTRIES, never NORMAL
# ---------------------------------------------------------------------------

def test_quarantine_expiry_freezes_not_normal(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "soak")
    trip_at = datetime.now(timezone.utc)
    _trip(trip_at)
    assert _read_state()["state"] == "KILL_PROCESS"

    expired_at = trip_at + timedelta(seconds=DAY + 30)
    status = load_breaker_status(now=expired_at, clear_path=str(_clear_path()))

    assert status["quarantined"] is False
    assert status["state"] == "FREEZE_NEW_ENTRIES"
    assert status["kill_process"] is False
    assert status["trip_count"] == 1  # the ladder keeps the count for 7 days

    on_disk = _read_state()
    assert on_disk["state"] == "FREEZE_NEW_ENTRIES"
    assert on_disk["state"] != "NORMAL"

    # Booting after expiry gives the requested (soak) profile; quarantine is over.
    policy = resolve_risk_policy(now=expired_at)
    assert policy.profile == "soak"

    # A second evaluation is idempotent: no further state churn.
    again = load_breaker_status(now=expired_at, clear_path=str(_clear_path()))
    assert again["state"] == "FREEZE_NEW_ENTRIES"
    assert _read_state()["state"] == "FREEZE_NEW_ENTRIES"


def test_three_trip_requirement_blocks_start_after_expiry(monkeypatch):
    """Expiry alone is not enough after 3 trips: the operator clear is required."""
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "soak")
    base = datetime.now(timezone.utc)
    _trip(base)
    _trip(base + timedelta(minutes=1))
    _trip(base + timedelta(minutes=2))

    # Quarantine for trip 3 is 96h; ask at 97h: expired but still >= 3 trips.
    after = base + timedelta(hours=97)
    status = load_breaker_status(now=after, clear_path=str(_clear_path()))
    assert status["quarantined"] is False
    assert status["requires_operator_clear"] is True
    assert status["state"] == "KILL_PROCESS"
    with pytest.raises(SystemExit):
        resolve_risk_policy(now=after)


# ---------------------------------------------------------------------------
# Adversarial: wall-clock rollback (NTP) never shortens the quarantine
# ---------------------------------------------------------------------------

def test_wall_clock_rollback_never_shortens_quarantine():
    trip_at = datetime.now(timezone.utc)
    breaker = _trip(trip_at)
    scheduled_until = datetime.fromisoformat(breaker["quarantine_until"])
    assert scheduled_until - trip_at == timedelta(seconds=DAY)

    # NTP steps the wall clock six hours backwards: still quarantined, and the
    # window is measured from the durable (file mtime >= tripped_at) reference.
    rolled_back = trip_at - timedelta(hours=6)
    status = load_breaker_status(now=rolled_back, clear_path=str(_clear_path()))
    assert status["clock_rollback"] is True
    assert status["quarantined"] is True
    assert status["kill_process"] is True
    until = datetime.fromisoformat(status["quarantine_until"])
    assert until >= scheduled_until
    assert until - trip_at >= timedelta(seconds=DAY)

    # A state file written by a clock that was already behind: the mtime is the
    # durable witness, so the full 24h is measured from the later timestamp.
    mtime = trip_at + timedelta(hours=2)
    os.utime(config.RISK_STATE_PATH, (mtime.timestamp(), mtime.timestamp()))
    status = load_breaker_status(
        now=trip_at + timedelta(hours=1), clear_path=str(_clear_path())
    )
    assert status["clock_rollback"] is True
    assert status["quarantined"] is True
    assert datetime.fromisoformat(status["quarantine_until"]) >= mtime + timedelta(
        seconds=DAY
    )

    # Once the clock is caught up again the quarantine still expires on schedule
    # (the rollback guard must never extend it beyond the scheduled window).
    status = load_breaker_status(
        now=trip_at + timedelta(seconds=DAY + 60), clear_path=str(_clear_path())
    )
    assert status["quarantined"] is False
    assert status["state"] == "FREEZE_NEW_ENTRIES"


# ---------------------------------------------------------------------------
# Adversarial: an operator clear file must be complete and authoritative
# ---------------------------------------------------------------------------

def _valid_clear(at: datetime) -> dict:
    return {
        "cleared_at": _iso(at),
        "operator alice": "unused",
        "operator": "alice",
        "reason": "manual review of the loss, sized down to soak",
    }


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"operator": "alice", "reason": "ok"}, id="missing-cleared-at"),
        pytest.param(
            {"cleared_at": "not-a-timestamp", "operator": "alice", "reason": "ok"},
            id="invalid-cleared-at",
        ),
        pytest.param(
            {"cleared_at": "", "operator": "alice", "reason": "ok"}, id="empty-cleared-at"
        ),
        pytest.param(
            {"cleared_at": 1700000000, "operator": "alice", "reason": "ok"},
            id="epoch-int-cleared-at",
        ),
        pytest.param(
            {
                # Timezone-naive timestamps are not a defensible clear time.
                "cleared_at": "2026-10-26T13:00:00",
                "operator": "alice",
                "reason": "ok",
            },
            id="naive-cleared-at",
        ),
        pytest.param(
            {"cleared_at": "2026-10-26T13:00:00+00:00", "reason": "ok"},
            id="missing-operator",
        ),
        pytest.param(
            {"cleared_at": "2026-10-26T13:00:00+00:00", "operator": "", "reason": "ok"},
            id="empty-operator",
        ),
        pytest.param(
            {
                "cleared_at": "2026-10-26T13:00:00+00:00",
                "operator": 7,
                "reason": "ok",
            },
            id="non-string-operator",
        ),
        pytest.param(
            {"cleared_at": "2026-10-26T13:00:00+00:00", "operator": "alice"},
            id="missing-reason",
        ),
        pytest.param(
            {
                "cleared_at": "2026-10-26T13:00:00+00:00",
                "operator": "alice",
                "reason": "   ",
            },
            id="blank-reason",
        ),
        pytest.param(["cleared_at"], id="not-an-object"),
        pytest.param("{not json", id="malformed-json"),
    ],
)
def test_operator_clear_file_missing_or_invalid_timestamp_rejected(payload, monkeypatch):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "soak")
    base = datetime.now(timezone.utc)
    for i in range(3):
        _trip(base + timedelta(minutes=i))
    now = base + timedelta(minutes=5)

    if isinstance(payload, str):
        _write_clear(payload, raw=True)
    else:
        _write_clear(payload)

    status = load_breaker_status(now=now, clear_path=str(_clear_path()))
    assert status["clear_rejection"], "an invalid clear file must be rejected loudly"
    assert status["cleared"] is False
    assert status["requires_operator_clear"] is True
    assert status["quarantined"] is True
    assert status["state"] == "KILL_PROCESS"

    with pytest.raises(SystemExit) as exc:
        resolve_risk_policy(now=now)
    assert exc.value.code == 1
    # The refused start left the ladder intact (no silent reset).
    assert _read_state()["breaker"]["trip_count"] == 3


def test_operator_clear_predating_the_trip_does_not_clear(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "soak")
    base = datetime.now(timezone.utc)
    for i in range(3):
        _trip(base + timedelta(minutes=10 + i))

    # Written BEFORE the trips: stale for this trip, so it cannot clear it.
    _write_clear(_valid_clear(base))

    now = base + timedelta(minutes=20)
    status = load_breaker_status(now=now, clear_path=str(_clear_path()))
    assert status["clear_stale"] is True
    assert status["cleared"] is False
    assert status["requires_operator_clear"] is True
    with pytest.raises(SystemExit):
        resolve_risk_policy(now=now)


# ---------------------------------------------------------------------------
# Adversarial: torn writes, corrupt state, failed replace
# ---------------------------------------------------------------------------

def test_trip_state_atomic_under_corruption(tmp_path, monkeypatch):
    path = _state_path()

    # (a) A truncated temp file from a writer that was kill -9'd must never be
    # read, merged or considered as state.
    path.write_text(
        json.dumps({"state": "NORMAL", "schema_version": 2}), encoding="utf-8"
    )
    torn = path.with_name(f"{path.name}.tmp.999999")
    torn.write_text('{"state": "KILL_PRO', encoding="utf-8")

    status = load_breaker_status(
        now=datetime.now(timezone.utc), clear_path=str(_clear_path())
    )
    assert status["trip_count"] == 0
    assert status["quarantined"] is False

    breaker = persist_breaker_trip(pnl=-1502.0, limit=-750.0)
    assert breaker["trip_count"] == 1
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "KILL_PROCESS"
    # The torn file was never merged into state and no new temp file leaked.
    assert torn.read_text(encoding="utf-8") == '{"state": "KILL_PRO'
    assert [p for p in tmp_path.glob("risk_state.json.tmp.*") if p != torn] == []

    # (b) A corrupt main file: the trip is authoritative and still recorded, and
    # the corrupt artifact is preserved beside it for forensics. The ladder now
    # CONTINUES from the companion latch (SPEC-W1-14: breaker_state.json is a
    # durable second copy), so a corruption of the primary can never reset the
    # trip_count back to 1 -- that would let a restart loop shorten its
    # quarantine by corrupting risk_state.json.
    assert (tmp_path / "breaker_state.json").exists()
    path.write_text('{"state": "NORMAL", "high_watermark_equ', encoding="utf-8")
    breaker = persist_breaker_trip(pnl=-900.0, limit=-750.0)
    assert breaker["trip_count"] == 2
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["state"] == "KILL_PROCESS"
    assert payload["breaker"]["trip_count"] == 2
    # The latch carries the same trip as the primary it just repaired.
    assert json.loads((tmp_path / "breaker_state.json").read_text(encoding="utf-8"))[
        "breaker"
    ]["trip_count"] == 2
    backups = list(tmp_path.glob("risk_state.json.corrupt.*"))
    assert backups, "the corrupt file must be preserved for forensics"
    assert backups[0].read_text(encoding="utf-8").startswith(
        '{"state": "NORMAL", "high_watermark_equ'
    )

    # (c) os.replace fails (kill -9 before the rename): the last good file
    # survives byte-identically, the temp file is cleaned up and the caller is
    # told the trip is not durable instead of silently continuing.
    previous = json.dumps(
        {
            "state": "NORMAL",
            "schema_version": 2,
            "high_watermark_equity": 25000.0,
            "breaker": None,
        },
        indent=2,
    )
    path.write_text(previous, encoding="utf-8")

    real_replace = os.replace

    def _failing_replace(src, dst):
        raise OSError("simulated kill -9 before replace")

    monkeypatch.setattr(os, "replace", _failing_replace)
    with pytest.raises(RuntimeError):
        persist_breaker_trip(pnl=-1502.0, limit=-750.0)
    monkeypatch.setattr(os, "replace", real_replace)

    assert path.read_text(encoding="utf-8") == previous
    assert [p for p in tmp_path.glob("risk_state.json.tmp.*") if p != torn] == []


def test_corrupt_state_never_reports_healthy_or_clears(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "growth_live")
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")

    _state_path().write_text("{ this is not json", encoding="utf-8")
    _write_clear(_valid_clear(datetime.now(timezone.utc)))

    status = load_breaker_status(
        now=datetime.now(timezone.utc), clear_path=str(_clear_path())
    )
    assert status["state"] == "KILL_PROCESS"
    assert status["kill_process"] is True
    assert status["cleared"] is False

    with pytest.raises(PromotionEvidenceError):
        verify_promotion_evidence(
            "growth_live", accounting_db_path=str(_state_path().parent / "none.db")
        )


# ---------------------------------------------------------------------------
# SPEC-W1-14 gap: a failed PRIMARY write must still quarantine the next boot
# (independent companion latch models/breaker_state.json)
# ---------------------------------------------------------------------------

def _failing_replace_for(target: Path):
    """``os.replace`` that fails only when the DESTINATION is ``target``."""
    real_replace = os.replace
    target_path = os.path.abspath(str(target))

    def _replace(src, dst, *args, **kwargs):
        if os.path.abspath(str(dst)) == target_path:
            raise OSError(f"simulated replace failure for {target}")
        return real_replace(src, dst, *args, **kwargs)

    return _replace


def test_enforce_circuit_breaker_primary_write_failure_still_quarantines(
    tmp_path, monkeypatch
):
    """The reviewed gap: a failed risk_state.json write re-armed the bot cleanly.

    ``_enforce_circuit_breaker`` must still leave a durable trip in the companion
    latch, and the next boot (``resolve_risk_policy``) must step down to ``soak``.
    """
    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    guardrails.record_equity_anchor(10_000.0)

    monkeypatch.setattr(os, "replace", _failing_replace_for(_state_path()))

    broker = _FakeBroker()
    policy = guardrails._RISK_PROFILES["research"]  # -$10 daily limit
    with pytest.raises(SystemExit) as exc:
        execution._enforce_circuit_breaker(broker, policy, _Snapshot(9_000.0))
    assert exc.value.code == 1
    assert broker.cancel_all_called == 1

    # The primary risk state could not be written at all...
    assert not _state_path().exists()
    # ...but the trip is durable in the independent latch.
    latch = _read_latch()
    assert latch["state"] == "KILL_PROCESS"
    assert latch["breaker"]["trip_count"] == 1
    assert latch["breaker"]["last_pnl"] == pytest.approx(-1000.0)
    assert latch["breaker"]["last_limit"] == pytest.approx(-10.0)
    assert latch["breaker"]["step_down_profile"] == BREAKER_STEP_DOWN_PROFILE
    # No torn temp file leaks from the failed primary write.
    assert not list(tmp_path.glob("risk_state.json.tmp.*"))

    # The restart must NOT re-arm growth_live: the latch alone enforces quarantine.
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "growth_live")
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")
    restarted = resolve_risk_policy(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert restarted.profile == BREAKER_STEP_DOWN_PROFILE
    assert restarted.profile != "growth_live"
    assert restarted.max_position_size_abs == 5.00

    status = load_breaker_status(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert status["quarantined"] is True
    assert status["kill_process"] is True
    assert status["breaker_state_path"] == str(_latch_path())


def test_legacy_check_circuit_breaker_primary_write_failure_still_quarantines(
    tmp_path, monkeypatch
):
    """Same guarantee for the legacy ``check_circuit_breaker`` entry point."""
    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    guardrails.record_equity_anchor(1_000.0)

    monkeypatch.setattr(os, "replace", _failing_replace_for(_state_path()))

    with pytest.raises(SystemExit) as exc:
        guardrails.check_circuit_breaker(900.0, loss_limit=-10.0)
    assert exc.value.code == 1

    assert not _state_path().exists()
    latch = _read_latch()
    assert latch["state"] == "KILL_PROCESS"
    assert latch["breaker"]["trip_count"] == 1
    assert latch["breaker"]["last_pnl"] == pytest.approx(-100.0)

    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "small_live")
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")
    assert (
        resolve_risk_policy(now=datetime.now(timezone.utc) + timedelta(minutes=5)).profile
        == BREAKER_STEP_DOWN_PROFILE
    )
    # The promotion gate sees the latch quarantine as well.
    with pytest.raises(PromotionEvidenceError) as gate_exc:
        verify_promotion_evidence(
            "growth_live", accounting_db_path=str(tmp_path / "no-ledger.db")
        )
    assert "QUARANTINE active" in str(gate_exc.value)


def test_latch_only_trip_resumes_the_ladder(tmp_path, monkeypatch):
    """A restart reads the latch's trip_count, so the ladder never restarts at 1."""
    # The legacy 24h anchor must be on disk BEFORE the primary risk-state write is
    # broken: the trip has to fire while ONLY ``risk_state.json`` is unwritable,
    # so the latch is the sole durable witness of trip #1.
    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    guardrails.record_equity_anchor(1_602.0)
    assert Path(config.STATE_PATH).exists()

    monkeypatch.setattr(os, "replace", _failing_replace_for(_state_path()))
    with pytest.raises(SystemExit) as exc:
        guardrails.check_circuit_breaker(100.0, loss_limit=-750.0)  # pnl = -1502
    assert exc.value.code == 1
    assert _read_latch()["breaker"]["trip_count"] == 1
    assert _read_latch()["breaker"]["last_pnl"] == pytest.approx(-1502.0)
    assert not _state_path().exists()

    # Replace works again: a second trip continues the ladder from the latch.
    monkeypatch.undo()
    monkeypatch.setattr(config, "STATE_PATH", str(tmp_path / "bot_state.json"))
    monkeypatch.setattr(config, "RISK_STATE_PATH", str(tmp_path / "risk_state.json"))
    monkeypatch.setattr(config, "BREAKER_STATE_PATH", str(tmp_path / "breaker_state.json"))
    monkeypatch.setattr(
        config, "BREAKER_TRIP_RESET_PATH", str(tmp_path / "breaker_clear.json")
    )

    breaker = persist_breaker_trip(pnl=-900.0, limit=-750.0)
    assert breaker["trip_count"] == 2
    assert _read_state()["breaker"]["trip_count"] == 2
    assert _read_latch()["breaker"]["trip_count"] == 2


def test_both_writes_failing_writes_emergency_sentinel(tmp_path, monkeypatch):
    """When NO trip write succeeds, an emergency sentinel keeps the bot halted."""
    real_replace = os.replace

    def _broken_replace(src, dst, *args, **kwargs):
        raise OSError("simulated filesystem failure")

    monkeypatch.setattr(os, "replace", _broken_replace)
    with pytest.raises(RuntimeError) as exc:
        persist_breaker_trip(pnl=-1502.0, limit=-750.0)
    assert "failed to durably persist the breaker trip" in str(exc.value)

    sentinel = Path(str(_latch_path()) + ".EMERGENCY")
    assert sentinel.exists(), "a failed trip must leave an emergency halt"
    assert json.loads(sentinel.read_text(encoding="utf-8"))["state"] == "KILL_PROCESS"
    assert sentinel.read_text(encoding="utf-8").count('"trip_count"') == 1

    monkeypatch.setattr(os, "replace", real_replace)

    status = load_breaker_status(now=datetime.now(timezone.utc))
    assert status["emergency"] is True
    assert status["corrupt"] is True
    assert status["state"] == "KILL_PROCESS"
    assert status["quarantined"] is True

    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "growth_live")
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")
    assert (
        resolve_risk_policy(now=datetime.now(timezone.utc) + timedelta(minutes=1)).profile
        == BREAKER_STEP_DOWN_PROFILE
    )
    with pytest.raises(PromotionEvidenceError) as gate_exc:
        verify_promotion_evidence(
            "growth_live", accounting_db_path=str(tmp_path / "no-ledger.db")
        )
    assert "UNTRUSTWORTHY" in str(gate_exc.value)


def test_corrupt_latch_fails_closed_and_trips_repair_it(tmp_path):
    """A corrupt breaker latch is never treated as 'no quarantine'."""
    _latch_path().write_text("{not json", encoding="utf-8")

    status = load_breaker_status(
        now=datetime.now(timezone.utc), clear_path=str(_clear_path())
    )
    assert status["state"] == "KILL_PROCESS"
    assert status["kill_process"] is True
    assert status["corrupt"] is True
    assert "breaker latch" in (status["corruption_reason"] or "")

    # A trip is authoritative: it preserves the corrupt latch for forensics and
    # rewrites a trustworthy copy.
    breaker = persist_breaker_trip(pnl=-1502.0, limit=-750.0)
    assert breaker["trip_count"] == 1
    assert _read_latch()["breaker"]["trip_count"] == 1
    assert list(tmp_path.glob("breaker_state.json.corrupt.*"))

    repaired = load_breaker_status(
        now=datetime.now(timezone.utc), clear_path=str(_clear_path())
    )
    assert repaired["corrupt"] is False
