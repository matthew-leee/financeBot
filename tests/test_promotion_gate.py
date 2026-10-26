"""Promotion evidence gate: growth_live must be EARNED from ledger fill truth.

The gate reads the immutable SQLite accounting ledger only. Legacy CSV trade
logs are advisory (row-count cross-check) and can never supply fills or PnL, so
the previous CSV-driven tests are re-expressed against a real ``AccountingLedger``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.accounting import AccountScope, AccountingLedger
from src.guardrails import (
    ALLOW_UNEARNED_PROMOTION_ENV,
    PromotionEvidenceError,
    verify_promotion_evidence,
)

_ENV = (ALLOW_UNEARNED_PROMOTION_ENV,)
START = datetime.now(timezone.utc) - timedelta(days=30)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# AccountingLedger helper (replaces the old CSV fixtures)
# ---------------------------------------------------------------------------

def round_trip_fills(
    pairs: int,
    *,
    buy_price: str = "100",
    sell_price: str = "101",
    buy_reference: str | None = "100",
) -> list[dict]:
    """``pairs`` deterministic buy/sell round trips with exact Decimal PnL."""
    base = datetime.now(timezone.utc) - timedelta(hours=3)
    fills: list[dict] = []
    for i in range(pairs):
        bought_at = base + timedelta(minutes=i)
        sold_at = bought_at + timedelta(seconds=30)
        buy = {
            "id": f"buy-{i}",
            "type": "FILL",
            "symbol": "AAPL",
            "side": "buy",
            "qty": "1",
            "price": buy_price,
            "transaction_time": bought_at.isoformat(),
        }
        sell = {
            "id": f"sell-{i}",
            "type": "FILL",
            "symbol": "AAPL",
            "side": "sell",
            "qty": "1",
            "price": sell_price,
            "transaction_time": sold_at.isoformat(),
            "reference_price": sell_price,
        }
        if buy_reference is not None:
            buy["reference_price"] = buy_reference
        fills.extend([buy, sell])
    return fills


def make_ledger(tmp_path, fills: list[dict], *, mode: str = "paper") -> AccountingLedger:
    ledger = AccountingLedger(
        tmp_path / "ledger.db",
        AccountScope(mode, "acct-1"),
        Decimal("100000"),
        START,
        empty_start_confirmed=True,
    )
    if fills:
        ledger.ingest_activities(fills)
    return ledger


def gate(tmp_path, *, ledger=None, **overrides) -> None:
    kwargs = dict(
        trades_log_path=str(tmp_path / "missing_trades.csv"),
        fills_log_path=str(tmp_path / "missing_fills.csv"),
        risk_state_path=str(tmp_path / "no_risk_state.json"),
        accounting_db_path=str(ledger.path if ledger is not None else tmp_path / "missing.db"),
    )
    kwargs.update(overrides)
    verify_promotion_evidence("growth_live", **kwargs)


def _write_state(tmp_path, payload: dict, name: str = "risk_state.json") -> str:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------------------
# Gate behavior
# ---------------------------------------------------------------------------

def test_lower_tier_profiles_are_never_gated(tmp_path):
    # No ledger, no state, no CSVs: lower tiers must sail through untouched.
    for profile in ("research", "micro_live", "small_live", "soak"):
        verify_promotion_evidence(
            profile,
            trades_log_path=str(tmp_path / "missing.csv"),
            fills_log_path=str(tmp_path / "missing2.csv"),
            risk_state_path=str(tmp_path / "no_state.json"),
            accounting_db_path=str(tmp_path / "no_ledger.db"),
        )


def test_growth_live_fails_closed_without_ledger(tmp_path):
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path)
    message = str(exc.value)
    assert "accounting ledger unavailable" in message
    assert "audit_account.py" in message


def test_growth_live_blocked_on_insufficient_fills(tmp_path):
    ledger = make_ledger(tmp_path, round_trip_fills(5))  # 10 fills
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger=ledger)
    message = str(exc.value)
    assert "10 executed fill(s)" in message
    assert "(need >= 50)" in message
    assert "accounting ledger" in message
    # The retired CSV-evidence wording must be gone from the verdict.
    assert "executed trades" not in message


def test_growth_live_blocked_on_negative_pnl(tmp_path):
    ledger = make_ledger(tmp_path, round_trip_fills(30, buy_price="100", sell_price="99"))
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger=ledger)
    message = str(exc.value)
    assert "net realized PnL is -30" in message
    assert "must be > 0" in message


def test_growth_live_passes_with_qualifying_ledger(tmp_path, capsys):
    ledger = make_ledger(tmp_path, round_trip_fills(26))  # 52 fills, +$26
    gate(tmp_path, ledger=ledger)
    out = capsys.readouterr().out
    assert "Evidence gate PASSED" in out
    assert "52 accountable fill(s)" in out
    assert str(ledger.path) in out


def test_growth_live_blocked_when_risk_state_is_kill(tmp_path):
    ledger = make_ledger(tmp_path, round_trip_fills(26))
    state = _write_state(
        tmp_path,
        {"state": "KILL_PROCESS", "schema_version": 2},
    )
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger=ledger, risk_state_path=state)
    assert "KILL_PROCESS" in str(exc.value)


def test_slippage_p95_budget_enforced_from_ledger_references(tmp_path):
    # 60 fills, positive PnL, 6 buys executed 40bps worse than arrival price.
    fills = round_trip_fills(30, sell_price="101")
    for i in range(6):
        buy = next(item for item in fills if item["id"] == f"buy-{i}")
        buy["price"] = "100.40"  # 40bps above the 100.00 arrival reference
    ledger = make_ledger(tmp_path, fills)
    evidence = ledger.trading_evidence(min_trades=50)
    assert evidence.slippage_bps_p95 == pytest.approx(40.0)
    assert evidence.realized_pnl > 0  # only slippage may fail this gate

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger=ledger, max_slippage_bps_p95=25.0)
    assert "p95 arrival-reference fill slippage 40.0bps" in str(exc.value)


# ---------------------------------------------------------------------------
# Operator override: loud, but bounded (SPEC-W1-14)
# ---------------------------------------------------------------------------

def test_operator_override_allows_but_shouts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")
    gate(tmp_path)
    out = capsys.readouterr().out
    assert "OVERRIDE ACTIVE" in out


def test_operator_override_does_not_bypass_quarantine(tmp_path, monkeypatch):
    ledger = make_ledger(tmp_path, round_trip_fills(26))
    state = _write_state(
        tmp_path,
        {
            "state": "FREEZE_NEW_ENTRIES",
            "schema_version": 2,
            "breaker": {
                "tripped_at": datetime.now(timezone.utc).isoformat(),
                "trip_count": 2,
                "last_pnl": -1502.0,
                "last_limit": -750.0,
                "quarantine_until": (
                    datetime.now(timezone.utc) + timedelta(hours=20)
                ).isoformat(),
                "step_down_profile": "soak",
            },
        },
    )
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger=ledger, risk_state_path=state)

    message = str(exc.value)
    assert "QUARANTINE active" in message
    assert "does NOT bypass" in message
    assert "IGNORED" in message
    assert "trip_count=2" in message


def test_operator_override_does_not_bypass_kill_or_corruption(tmp_path, monkeypatch):
    monkeypatch.setenv(ALLOW_UNEARNED_PROMOTION_ENV, "true")
    kill_path = _write_state(tmp_path, {"state": "KILL_PROCESS"}, name="kill.json")
    with pytest.raises(PromotionEvidenceError):
        gate(tmp_path, risk_state_path=kill_path)

    corrupt = tmp_path / "corrupt_state.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, risk_state_path=str(corrupt))
    assert "risk state artifact INVALID" in str(exc.value)


def test_invalid_gate_thresholds_fail_closed(tmp_path):
    ledger = make_ledger(tmp_path, round_trip_fills(26))
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger=ledger, max_slippage_bps_p95=float("nan"))
    assert "max_slippage_bps_p95 must be finite" in str(exc.value)

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger=ledger, min_trades=-1)
    assert "min_trades must be >= 0" in str(exc.value)


def test_expired_quarantine_does_not_block_fresh_evidence(tmp_path):
    ledger = make_ledger(tmp_path, round_trip_fills(26))
    state = _write_state(
        tmp_path,
        {
            "state": "FREEZE_NEW_ENTRIES",
            "schema_version": 2,
            "breaker": {
                "trip_count": 1,
                "quarantine_until": (
                    datetime.now(timezone.utc) - timedelta(hours=1)
                ).isoformat(),
            },
        },
    )
    gate(tmp_path, ledger=ledger, risk_state_path=state)
