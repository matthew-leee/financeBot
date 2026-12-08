"""SPEC-W7-07b Stage 1: Unlock Artificial Settings Cages (T1.1-T1.3).

Covers universe cap removal, Option 2A paper sizing / uncapped slots /
turnover damping, and AI daily budget unblock -- positive, negative,
fail-closed, AI-lock, quarantine, virtual-equity, live-wiring, tamper and
overrun cases. 100% offline (no network, no order submission).
"""

from __future__ import annotations

import dataclasses
import inspect
import math
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

import config
import run_bot
from src import guardrails, universe
from src.guardrails import (
    HARD_MAX_DAILY_LOSS_PCT,
    RiskConfigurationError,
    RiskLimits,
    RiskPolicy,
    _MAX_OPEN_POSITIONS_SANITY_CAP,
    _QUARANTINE_STEP_DOWN_PROFILES,
    _RISK_PROFILES,
    resolve_daily_loss_threshold,
    resolve_effective_equity,
    resolve_effective_slots,
    resolve_position_cap,
    resolve_risk_policy,
)
from src.llm.ledger import (
    DAILY_LIMIT_USD,
    MAX_DAILY_LIMIT_USD,
    BudgetLedger,
    LedgerCorruptError,
)
from src.system1.ledger import (
    SYSTEM1_DAILY_LIMIT_USD,
    SYSTEM1_MAX_DAILY_LIMIT_USD,
    SystemOneBudgetLedger,
)
from src.tactical_executor import (
    TacticalExecutor,
    convert_weight_delta_to_order_intent,
)

_RISK_ENV = (
    "FINANCEBOT_RISK_PROFILE",
    "FINANCEBOT_MAX_POSITION_PCT",
    "FINANCEBOT_MAX_GROSS_EXPOSURE_PCT",
    "FINANCEBOT_DAILY_LOSS_LIMIT_PCT",
    "FINANCEBOT_MAX_POSITION_SIZE_ABS",
    "FINANCEBOT_DAILY_LOSS_LIMIT_ABS",
    "FINANCEBOT_MAX_OPEN_POSITIONS",
    "FINANCEBOT_VIRTUAL_EQUITY_USD",
    "FINANCEBOT_SLOTS_FOLLOW_UNIVERSE",
    "FINANCEBOT_FORCE_CASH_ACCOUNT_DAMPING",
    "FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE",
    "FINANCEBOT_PAPER",
    "FINANCEBOT_LLM_DAILY_BUDGET_USD",
    "FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _RISK_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "PAPER", True)
    monkeypatch.setattr(config, "SLOTS_FOLLOW_UNIVERSE", True)
    monkeypatch.setattr(config, "CASH_ACCOUNT_TURNOVER_DAMPING", True)
    monkeypatch.setattr(config, "FORCE_CASH_ACCOUNT_TURNOVER_DAMPING", False)


def _resolve_kwargs(tmp_path):
    return {
        "risk_state_path": str(tmp_path / "risk_state.json"),
        "clear_path": str(tmp_path / "breaker_clear.json"),
    }


# ---------------------------------------------------------------------------
# T1.1 -- Universe size cap removal
# ---------------------------------------------------------------------------


def test_t11_cap_constants():
    assert universe._CAP_MIN == 1
    assert universe._CAP_MAX == 5000
    assert config.MAX_LIVE_UNIVERSE_SANITY_CAP == 5000


def test_t11_parse_max_live_universe_size_positive():
    assert config.parse_max_live_universe_size("500") == 500
    assert config.parse_max_live_universe_size(99) == 99
    assert config.parse_max_live_universe_size(200) == 200
    assert config.parse_max_live_universe_size(500) == 500
    assert config.parse_max_live_universe_size(5000) == 5000
    assert config.parse_max_live_universe_size(" 250 ") == 250


@pytest.mark.parametrize("bad", [None, True, False, "0", "-1", "5001", 0, -5, 5001, "abc", "500.0", "5.5", 500.0, "", "  "])
def test_t11_parse_max_live_universe_size_fail_closed(bad):
    with pytest.raises(ValueError):
        config.parse_max_live_universe_size(bad)


def test_t11_resolve_cap_honors_owner_values_without_50_clamp():
    for size in (99, 200, 500, 5000):
        assert universe._resolve_cap(size) == size


def test_t11_resolve_cap_precedence_arg_over_env_over_config(monkeypatch):
    monkeypatch.setattr(config, "MAX_LIVE_UNIVERSE_SIZE", 500)
    monkeypatch.setenv("FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE", "200")
    assert universe._resolve_cap(None) == 200
    assert universe._resolve_cap(99) == 99  # explicit arg wins
    assert universe._resolve_cap(5000) == 5000  # never clamped to 50


@pytest.mark.parametrize("bad", [0, -1, 5001, True, False, 11.5, "99"])
def test_t11_resolve_cap_fail_closed(bad):
    with pytest.raises(universe.UniverseError):
        universe._resolve_cap(bad)


def test_t11_resolve_cap_env_fail_closed(monkeypatch):
    monkeypatch.setenv("FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE", "5001")
    with pytest.raises(universe.UniverseError):
        universe._resolve_cap(None)
    monkeypatch.setenv("FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE", "0")
    with pytest.raises(universe.UniverseError):
        universe._resolve_cap(None)
    monkeypatch.setenv("FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE", "abc")
    with pytest.raises(universe.UniverseError):
        universe._resolve_cap(None)


# ---------------------------------------------------------------------------
# T1.2 -- Slots, offensive_paper, owner overrides, virtual equity
# ---------------------------------------------------------------------------


def test_t12_slots_follow_default_and_uncapped():
    # Config default is True in the tree (test env may not override it).
    assert config.SLOTS_FOLLOW_UNIVERSE is True
    policy = _RISK_PROFILES["research"]
    assert resolve_effective_slots(policy, 120) == 120
    assert resolve_effective_slots(policy, 250) == 250
    assert resolve_effective_slots(policy, 0) == int(policy.max_open_positions)
    assert resolve_effective_slots(policy, None) == int(policy.max_open_positions)
    assert resolve_effective_slots(policy, 120, slots_follow_universe=False) == int(
        policy.max_open_positions
    )


def test_t12_explicit_slots_win_over_universe(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "offensive_micro")
    monkeypatch.setenv("FINANCEBOT_MAX_OPEN_POSITIONS", "7")
    policy = resolve_risk_policy(**_resolve_kwargs(tmp_path))
    assert policy.max_open_positions == 7
    assert policy.max_open_positions_explicit is True
    assert resolve_effective_slots(policy, 250) == 7


def test_t12_offensive_paper_profile_values():
    assert "offensive_paper" in _RISK_PROFILES
    assert "offensive_paper" in _QUARANTINE_STEP_DOWN_PROFILES
    policy = _RISK_PROFILES["offensive_paper"]
    assert policy.profile == "offensive_paper"
    assert policy.max_position_pct == 0.15
    assert policy.max_gross_exposure_pct == 1.00
    assert policy.daily_loss_pct == 0.06
    assert policy.max_position_size_abs == 25000.00
    assert policy.daily_loss_limit_abs == 10000.00
    assert policy.max_open_positions == 500
    assert policy.drawdown_ladder is not None


def test_t12_offensive_paper_percent_sizing_on_100k():
    policy = _RISK_PROFILES["offensive_paper"]
    assert resolve_position_cap(policy, 100_000.0) == pytest.approx(15_000.0)
    assert resolve_daily_loss_threshold(policy, 100_000.0) == pytest.approx(-6_000.0)


def test_t12_offensive_paper_paper_only_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "offensive_paper")
    monkeypatch.setattr(config, "PAPER", False)
    with pytest.raises(RiskConfigurationError, match="paper-only"):
        resolve_risk_policy(**_resolve_kwargs(tmp_path))
    monkeypatch.setattr(config, "PAPER", True)
    policy = resolve_risk_policy(**_resolve_kwargs(tmp_path))
    assert policy.profile == "offensive_paper"


def test_t12_owner_overrides_position_pct_abs_daily_slots(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "micro_live")
    monkeypatch.setenv("FINANCEBOT_MAX_POSITION_PCT", "0.90")
    monkeypatch.setenv("FINANCEBOT_MAX_GROSS_EXPOSURE_PCT", "0.99")
    monkeypatch.setenv("FINANCEBOT_MAX_POSITION_SIZE_ABS", "99999")
    monkeypatch.setenv("FINANCEBOT_DAILY_LOSS_LIMIT_ABS", "99999")
    monkeypatch.setenv("FINANCEBOT_MAX_OPEN_POSITIONS", "123")
    policy = resolve_risk_policy(**_resolve_kwargs(tmp_path))
    assert policy.max_position_pct == 0.90
    assert policy.max_gross_exposure_pct == 0.99
    assert policy.max_position_size_abs == 99999.0
    assert policy.daily_loss_limit_abs == 99999.0
    assert policy.max_open_positions == 123
    assert policy.max_open_positions_explicit is True


def test_t12_daily_loss_hard_ceiling_minus_6pct(monkeypatch, tmp_path):
    assert HARD_MAX_DAILY_LOSS_PCT == 0.06
    assert _MAX_OPEN_POSITIONS_SANITY_CAP == 5000
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "offensive_micro")
    monkeypatch.setenv("FINANCEBOT_DAILY_LOSS_LIMIT_PCT", "0.99")
    policy = resolve_risk_policy(**_resolve_kwargs(tmp_path))
    assert policy.daily_loss_pct == 0.06
    monkeypatch.setenv("FINANCEBOT_DAILY_LOSS_LIMIT_PCT", "0.05")
    assert resolve_risk_policy(**_resolve_kwargs(tmp_path)).daily_loss_pct == 0.05
    monkeypatch.setenv("FINANCEBOT_DAILY_LOSS_LIMIT_PCT", "0.06")
    assert resolve_risk_policy(**_resolve_kwargs(tmp_path)).daily_loss_pct == 0.06


@pytest.mark.parametrize(
    "name,value",
    [
        ("FINANCEBOT_MAX_POSITION_PCT", "2"),
        ("FINANCEBOT_MAX_POSITION_PCT", "0"),
        ("FINANCEBOT_MAX_POSITION_PCT", "-0.1"),
        ("FINANCEBOT_MAX_POSITION_PCT", "NaN"),
        ("FINANCEBOT_MAX_POSITION_PCT", "inf"),
        ("FINANCEBOT_MAX_POSITION_PCT", "abc"),
        ("FINANCEBOT_MAX_GROSS_EXPOSURE_PCT", "1.5"),
        ("FINANCEBOT_MAX_GROSS_EXPOSURE_PCT", "0"),
        ("FINANCEBOT_DAILY_LOSS_LIMIT_PCT", "1.5"),
        ("FINANCEBOT_DAILY_LOSS_LIMIT_PCT", "0"),
        ("FINANCEBOT_DAILY_LOSS_LIMIT_PCT", "-0.01"),
        ("FINANCEBOT_MAX_POSITION_SIZE_ABS", "-5"),
        ("FINANCEBOT_MAX_POSITION_SIZE_ABS", "0"),
        ("FINANCEBOT_MAX_POSITION_SIZE_ABS", "notnum"),
        ("FINANCEBOT_MAX_POSITION_SIZE_ABS", "NaN"),
        ("FINANCEBOT_DAILY_LOSS_LIMIT_ABS", "-1"),
        ("FINANCEBOT_DAILY_LOSS_LIMIT_ABS", "inf"),
        ("FINANCEBOT_MAX_OPEN_POSITIONS", "0"),
        ("FINANCEBOT_MAX_OPEN_POSITIONS", "5001"),
        ("FINANCEBOT_MAX_OPEN_POSITIONS", "-1"),
        ("FINANCEBOT_MAX_OPEN_POSITIONS", "abc"),
        ("FINANCEBOT_MAX_OPEN_POSITIONS", "2.5"),
        ("FINANCEBOT_VIRTUAL_EQUITY_USD", "-100"),
        ("FINANCEBOT_VIRTUAL_EQUITY_USD", "0"),
        ("FINANCEBOT_VIRTUAL_EQUITY_USD", "abc"),
        ("FINANCEBOT_VIRTUAL_EQUITY_USD", "NaN"),
        ("FINANCEBOT_VIRTUAL_EQUITY_USD", "inf"),
    ],
)
def test_t12_invalid_owner_overrides_fail_closed(monkeypatch, tmp_path, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RiskConfigurationError):
        resolve_risk_policy(**_resolve_kwargs(tmp_path))


def test_t12_virtual_equity_parse_and_scaling(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "offensive_paper")
    monkeypatch.setenv("FINANCEBOT_VIRTUAL_EQUITY_USD", "5000")
    policy = resolve_risk_policy(**_resolve_kwargs(tmp_path))
    assert policy.virtual_equity_usd == 5000.0
    # $100k paper scaled down to $5k virtual bankroll
    assert resolve_effective_equity(policy, 100_000.0) == 5000.0
    assert resolve_position_cap(policy, 100_000.0) == pytest.approx(750.0)
    assert resolve_daily_loss_threshold(policy, 100_000.0) == pytest.approx(-300.0)
    # Never exceeds real equity
    assert resolve_effective_equity(policy, 1_000.0) == 1_000.0
    assert resolve_effective_equity(policy, 5_000.0) == 5_000.0
    # Fail closed on unknown/invalid real equity (never fabricate from virtual)
    assert resolve_effective_equity(policy, None) is None
    assert resolve_effective_equity(policy, 0.0) is None
    assert resolve_effective_equity(policy, -1.0) is None
    assert resolve_effective_equity(policy, float("nan")) is None
    assert resolve_effective_equity(policy, float("inf")) is None
    # Unknown equity falls back to absolute caps
    assert resolve_position_cap(policy, None) == 25000.0
    assert resolve_daily_loss_threshold(policy, None) == -10000.0


def test_t12_virtual_equity_unset_and_risklimits_wiring():
    base = _RISK_PROFILES["research"]
    assert base.virtual_equity_usd is None
    assert base.max_open_positions_explicit is False
    assert resolve_effective_equity(base, 1000.0) == 1000.0
    limits = RiskLimits.from_policy(_RISK_PROFILES["offensive_paper"], equity=100_000.0)
    assert limits.virtual_equity_usd is None
    assert limits.max_open_positions == 500
    limits2 = RiskLimits.from_policy(
        _RISK_PROFILES["offensive_paper"], equity=100_000.0, universe_size=250
    )
    assert limits2.max_open_positions == 250  # follows universe (not explicit)
    # position_cap honors virtual equity
    virt = dataclasses.replace(_RISK_PROFILES["offensive_paper"], virtual_equity_usd=5000.0)
    limits3 = RiskLimits.from_policy(virt, equity=100_000.0)
    assert limits3.virtual_equity_usd == 5000.0
    assert limits3.position_cap(100_000.0) == pytest.approx(750.0)
    assert limits3.position_cap(None) == 25000.0


def test_t12_quarantine_step_down_still_clamps_to_soak(monkeypatch, tmp_path):
    monkeypatch.setenv("FINANCEBOT_RISK_PROFILE", "growth_live")
    monkeypatch.setenv("FINANCEBOT_MAX_POSITION_SIZE_ABS", "99999")
    monkeypatch.setenv("FINANCEBOT_DAILY_LOSS_LIMIT_ABS", "99999")
    monkeypatch.setenv("FINANCEBOT_MAX_POSITION_PCT", "0.99")
    monkeypatch.setenv("FINANCEBOT_MAX_OPEN_POSITIONS", "99")

    def _fake_status(**kwargs):
        return {
            "requires_operator_clear": False,
            "quarantined": True,
            "quarantine_until": "2026-12-06T12:00:00+00:00",
            "trip_count": 1,
            "last_pnl": -1502.0,
            "last_limit": -750.0,
            "tripped_at": "2026-12-05T12:00:00+00:00",
            "clear_path": str(tmp_path / "breaker_clear.json"),
            "state": "KILL_PROCESS",
            "kill_process": True,
            "step_down_profile": "soak",
            "cleared": False,
        }

    monkeypatch.setattr(guardrails, "load_breaker_status", _fake_status)
    policy = resolve_risk_policy(**_resolve_kwargs(tmp_path))
    assert policy.profile == "soak"
    assert policy.max_position_size_abs == 5.00
    assert policy.daily_loss_limit_abs == 10.00
    assert policy.max_gross_exposure_pct == 0.05
    assert policy.max_open_positions == 50  # clamped to soak, not 99/5000


def test_t12_policy_and_limits_frozen_against_ai_mutation(tmp_path):
    policy = resolve_risk_policy(**_resolve_kwargs(tmp_path))
    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.max_position_size_abs = 1_000_000  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.max_open_positions = 5000  # type: ignore[misc]
    limits = RiskLimits.from_config()
    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.max_open_positions = 5000  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.max_position_size_abs = 1_000_000  # type: ignore[misc]


# ---------------------------------------------------------------------------
# T1.2 -- Turnover damping + reduce_only + effective-equity entries
# ---------------------------------------------------------------------------


class _CountingBroker:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def is_cash_account(self):
        self.calls += 1
        return self.result


def _executor_with_broker(broker, tmp_path):
    class _Registry:
        def verify(self, roles):
            return None

    return TacticalExecutor(
        strategist=None,
        portfolio_manager=None,
        feature_store=None,
        risk_machine=None,
        broker=broker,
        model_registry=_Registry(),
    )


def test_t12_turnover_skipped_for_margin_paper_and_unknown(monkeypatch, tmp_path):
    for result in (False, None):
        broker = _CountingBroker(result)
        ex = _executor_with_broker(broker, tmp_path)
        assert ex._should_apply_turnover_dampening() is False
        assert ex._cached_is_cash_account is None or ex._cached_is_cash_account is False
    # Missing broker entirely -> unknown -> no damping
    ex = _executor_with_broker(None, tmp_path)
    assert ex._should_apply_turnover_dampening() is False


def test_t12_turnover_applied_for_cash_and_cached(monkeypatch, tmp_path):
    broker = _CountingBroker(True)
    ex = _executor_with_broker(broker, tmp_path)
    assert ex._should_apply_turnover_dampening() is True
    assert ex._cached_is_cash_account is True
    assert broker.calls == 1
    assert ex._should_apply_turnover_dampening() is True
    assert broker.calls == 1  # cached, no second get_account()


def test_t12_turnover_disabled_and_forced(monkeypatch, tmp_path):
    broker = _CountingBroker(True)
    ex = _executor_with_broker(broker, tmp_path)
    monkeypatch.setattr(config, "CASH_ACCOUNT_TURNOVER_DAMPING", False)
    assert ex._should_apply_turnover_dampening() is False
    monkeypatch.setattr(config, "CASH_ACCOUNT_TURNOVER_DAMPING", True)
    # Force flag beats margin/paper (False) -> True
    margin = _CountingBroker(False)
    ex2 = _executor_with_broker(margin, tmp_path)
    monkeypatch.setattr(config, "FORCE_CASH_ACCOUNT_TURNOVER_DAMPING", True)
    assert ex2._should_apply_turnover_dampening() is True
    # Env var also forces
    monkeypatch.setattr(config, "FORCE_CASH_ACCOUNT_TURNOVER_DAMPING", False)
    monkeypatch.setenv("FINANCEBOT_FORCE_CASH_ACCOUNT_DAMPING", "true")
    ex3 = _executor_with_broker(_CountingBroker(False), tmp_path)
    assert ex3._should_apply_turnover_dampening() is True


class _Snap:
    def __init__(self, equity, weight=0.0, positions=None):
        self.equity = equity
        self.positions = positions or {}
        self._weight = weight

    def weight(self, symbol):
        return self._weight


def _edge():
    from src.edge import evaluate_net_edge

    return evaluate_net_edge(
        expected_return=0.05,
        horizon_days=1,
        reference_price=100.0,
        bid=99.99,
        ask=100.01,
        quote_age_seconds=0.0,
        symbol="AAA",
        atr_bps=None,
        urgency=0.2,
    )


def test_t12_reduce_only_exit_unclamped_and_ignores_virtual():
    from src.tactical_executor import TacticalSignal

    signal = TacticalSignal(symbol="AAA", action="sell", urgency=1.0, confidence=1.0, limit_price=None, reason="exit")
    # $500 position under a small cap + tiny virtual equity: exit still closes in full.
    snap = _Snap(equity=100_000.0, weight=0.005, positions={"AAA": {"quantity": 500.0}})
    # held_qty path needs position objects with .quantity; dict form works via _position_field
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=-0.005,
        snapshot=snap,
        latest_price=100.0,
        signal=signal,
        edge=None,
        max_position_notional=5.0,
        effective_equity=1.0,
    )
    assert intent is not None
    assert intent.reduce_only is True
    assert intent.quantity == pytest.approx(5.0)
    assert intent.target_weight_after == pytest.approx(0.0)


def test_t12_entry_sizes_with_effective_equity():
    from src.tactical_executor import TacticalSignal

    signal = TacticalSignal(symbol="AAA", action="buy", urgency=0.2, confidence=1.0, limit_price=None, reason="test")
    snap = _Snap(equity=100_000.0)
    # Without virtual equity: 0.15 * 100k = 15k (capped by position_cap 25k)
    intent = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.15,
        snapshot=snap,
        latest_price=100.0,
        signal=signal,
        edge=_edge(),
        max_position_notional=25_000.0,
    )
    assert intent is not None
    assert intent.quantity * 100.0 == pytest.approx(15_000.0, rel=1e-6)
    # With $5k virtual equity: 0.15 * 5k = 750
    intent2 = convert_weight_delta_to_order_intent(
        symbol="AAA",
        delta_weight=0.15,
        snapshot=snap,
        latest_price=100.0,
        signal=signal,
        edge=_edge(),
        max_position_notional=25_000.0,
        effective_equity=5_000.0,
    )
    assert intent2 is not None
    assert intent2.quantity * 100.0 == pytest.approx(750.0, rel=1e-6)


# ---------------------------------------------------------------------------
# T1.3 -- AI daily budget unblock
# ---------------------------------------------------------------------------


def test_t13_config_budget_defaults_and_maxima():
    assert config.LLM_DAILY_BUDGET_MAX_USD == Decimal("50.00")
    assert config.LLM_DAILY_BUDGET_USD == Decimal("2.00")
    assert config.SYSTEM1_DAILY_BUDGET_MAX_USD == Decimal("25.00")
    assert config.SYSTEM1_DAILY_BUDGET_USD == Decimal("0.25")
    assert config.parse_llm_daily_budget_usd("2.00") == Decimal("2.00")
    assert config.parse_llm_daily_budget_usd("50.00") == Decimal("50.00")
    assert config.parse_system1_daily_budget_usd("0.25") == Decimal("0.25")
    assert config.parse_system1_daily_budget_usd("25.00") == Decimal("25.00")


@pytest.mark.parametrize("bad", [None, True, False, "0", "-1", "50.01", "abc", "NaN", "inf", "-inf", float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity")])
def test_t13_llm_budget_fail_closed(bad):
    with pytest.raises(ValueError):
        config.parse_llm_daily_budget_usd(bad)


@pytest.mark.parametrize("bad", [None, True, False, "0", "-1", "25.01", "abc", "NaN", "inf", float("nan"), float("inf"), Decimal("NaN")])
def test_t13_system1_budget_fail_closed(bad):
    with pytest.raises(ValueError):
        config.parse_system1_daily_budget_usd(bad)


def test_t13_ledger_constants_and_all():
    assert DAILY_LIMIT_USD == Decimal("2.00")
    assert MAX_DAILY_LIMIT_USD == Decimal("50.00")
    assert SYSTEM1_DAILY_LIMIT_USD == Decimal("0.25")
    assert SYSTEM1_MAX_DAILY_LIMIT_USD == Decimal("25.00")
    from src.llm import ledger as llm_ledger
    from src.system1 import ledger as s1_ledger

    assert "MAX_DAILY_LIMIT_USD" in llm_ledger.__all__
    assert "SYSTEM1_MAX_DAILY_LIMIT_USD" in s1_ledger.__all__


def test_t13_budget_ledger_accepts_up_to_50_and_rejects_above(tmp_path):
    ok = BudgetLedger(tmp_path / "ok.db", daily_limit_usd=Decimal("50.00"))
    assert ok.daily_limit_usd == Decimal("50.00")
    ok2 = BudgetLedger(tmp_path / "ok2.db", daily_limit_usd=Decimal("2.00"))
    assert ok2.daily_limit_usd == Decimal("2.00")
    for bad in (Decimal("50.000001"), Decimal("100"), Decimal("0"), Decimal("-1"), Decimal("NaN"), 0.5, True):
        with pytest.raises(ValueError):
            BudgetLedger(tmp_path / "bad.db", daily_limit_usd=bad)  # type: ignore[arg-type]


def test_t13_system1_ledger_accepts_up_to_25_and_rejects_above(tmp_path):
    ok = SystemOneBudgetLedger(tmp_path / "ok.db", daily_limit_usd=Decimal("25.00"))
    assert ok.daily_limit_usd == Decimal("25.00")
    for bad in (Decimal("25.000001"), Decimal("50"), Decimal("0"), 0.25, True):
        with pytest.raises(ValueError):
            SystemOneBudgetLedger(tmp_path / "bad.db", daily_limit_usd=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["100", "0", "-1"])
def test_t13_budget_tamper_rejected(tmp_path, bad):
    from datetime import date, datetime, timezone

    day = date(2026, 12, 5)
    path = tmp_path / "tampered.db"

    class _Clock:
        def __call__(self):
            return datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

    ledger = BudgetLedger(path, clock=_Clock())
    ledger.reserve(call_id="seed", role="digestor", model_id="test/model", max_cost_usd=Decimal("0.01"))
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE budget_days SET limit_usd=? WHERE day=?", (bad, day.isoformat()))
    reopened = BudgetLedger(path, clock=_Clock())
    with pytest.raises(LedgerCorruptError):
        reopened.day_totals(day)


def test_t13_ledger_reserve_reconcile_and_halt_intel(tmp_path):
    from datetime import datetime, timezone

    from src.llm.models import ModelSpec, Usage

    class _Clock:
        def __init__(self):
            self.now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

        def __call__(self):
            return self.now

    spec = ModelSpec(
        model_id="test/overrun",
        provider="openrouter",
        tier="A",
        price_in_per_m=Decimal("0"),
        price_out_per_m=Decimal("0"),
        price_cache_read_per_m=Decimal("0"),
        price_cache_write_per_m=Decimal("0"),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=False,
        supports_reasoning_effort=True,
        verified_at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        source="https://example.invalid/model/endpoints#sha256=test",
    )
    ledger = BudgetLedger(tmp_path / "halt.db", daily_limit_usd=Decimal("2.00"), clock=_Clock())
    res = ledger.reserve(call_id="c1", role="digestor", model_id=spec.model_id, max_cost_usd=Decimal("0.01"))
    assert res.reserved_usd == Decimal("0.01")
    rec = ledger.reconcile(res, usage=Usage(prompt_tokens=1, completion_tokens=1, provider_cost_usd=Decimal("1001")), model=spec)
    assert rec.overrun is True
    from datetime import date

    totals = ledger.day_totals(date(2026, 12, 5))
    assert totals.mode.value == "halt_intel"


def test_t13_system1_halt_and_isolation(tmp_path):
    from datetime import datetime, timezone

    class _Clock:
        def __call__(self):
            return datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

    ledger = SystemOneBudgetLedger(tmp_path / "s1.db", daily_limit_usd=Decimal("0.25"), clock=_Clock())
    res = ledger.reserve(model_id="perplexity/pplx-decider-v1.2-20261016", rubric_id="r", idempotency_key="k", payload_bytes=100)
    assert res.reserved_usd > 0
    from src.system1.ledger import SystemOneUsage

    actual = ledger.reconcile(res, usage=SystemOneUsage(input_tokens=10, output_tokens=1, provider_cost_usd=Decimal("0.30")))
    assert actual == Decimal("0.30")
    assert ledger.is_halted()


# ---------------------------------------------------------------------------
# Live wiring (Rule #10)
# ---------------------------------------------------------------------------


def test_live_wiring_run_dual():
    source = inspect.getsource(run_bot.run_dual)
    assert "resolve_risk_policy()" in source
    assert "resolve_effective_slots" in source
    assert "RiskLimits.from_policy" in source
    assert "universe_size" in source
    assert "_resolve_dual_universe" in source or "CORE_UNIVERSE" in source


def test_live_wiring_execution():
    from src import execution

    src_run = inspect.getsource(execution.run)
    assert "resolve_effective_slots" in src_run
    assert "resolve_live_universe" in src_run
    src_refresh = inspect.getsource(execution._maybe_refresh_universe)
    assert "resolve_effective_slots" in src_refresh
    src_check = inspect.getsource(execution._ProjectedLedger.check_buy)
    assert "resolve_effective_equity" in src_check


def test_live_wiring_venues_and_digestor():
    runner = Path("ops/venues_paper_runner.py").read_text(encoding="utf-8")
    assert "BudgetLedger(ledger_path, daily_limit_usd=config.LLM_DAILY_BUDGET_USD)" in runner
    # No hardcoded $0.50 BudgetLedger construction remains at that site.
    assert 'daily_limit_usd=_Decimal("0.50")' not in runner
    digestor = Path("src/llm/digestor.py").read_text(encoding="utf-8")
    assert "LLM_DAILY_BUDGET_USD" in digestor
    assert 'Decimal("2.00")' in digestor
    assert 'Decimal("0.50")' not in digestor
