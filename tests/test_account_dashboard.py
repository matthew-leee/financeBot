"""Strict read-only account-ledger projection tests."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pandas as pd
import pytest

from src.account_dashboard import (
    POSITION_COLUMNS,
    AccountSnapshot,
    load_account_snapshot,
    verified_performance,
)


class _Scope:
    mode = "paper"
    account_id = "acct-123"


class _Summary:
    scope = _Scope()


class _Report:
    ok = True
    issues = ()


class _Ledger:
    def __init__(self) -> None:
        self.closed = False

    def positions(self):
        return {
            "AAPL": {
                "qty": Decimal("2.5"),
                "avg_price": Decimal("100"),
                "cost_basis": Decimal("250"),
                "acquired_at": "2026-01-01T00:00:00Z",
                "latest_buy_at": "2026-01-01T00:00:00Z",
            }
        }

    def balances(self):
        return {
            "cash": Decimal("40"),
            "opening_cash": Decimal("200"),
            "realized_pnl": Decimal("10"),
            "fees_paid": Decimal("1.25"),
            "equity_basis": Decimal("290"),
            "unreconciled_count": 0,
        }

    def summary(self):
        return {"scope": {"mode": "paper", "account_id": "acct-123"}}

    def latest_snapshot(self):
        return {
            "snapshot_at": "2026-01-02T00:00:00Z",
            "reconciliation": {"ok": True, "issues": []},
        }

    def reconcile(self, broker_cash, positions):
        return _Report()

    def equity_history(self):
        return None

    def close(self) -> None:
        self.closed = True


def test_load_uses_exact_readonly_contract_and_ignores_equity_basis(monkeypatch, tmp_path) -> None:
    path = tmp_path / "ledger.db"
    path.write_bytes(b"")
    ledgers: list[_Ledger] = []

    def open_readonly(_path):
        ledger = _Ledger()
        ledgers.append(ledger)
        return ledger

    monkeypatch.setattr("src.account_dashboard._load_ledger", lambda _path: open_readonly(_path))

    snapshot = load_account_snapshot(str(path), now=datetime(2026, 1, 2, tzinfo=timezone.utc))

    assert snapshot.available is True
    assert snapshot.scope_mode == "paper"
    assert snapshot.account_id == "acct-123"
    assert snapshot.cash == pytest.approx(40.0)
    assert snapshot.equity is None
    assert snapshot.book_cost_basis == pytest.approx(290.0)
    assert snapshot.fees_paid == pytest.approx(1.25)
    assert snapshot.reconciliation_ok is True
    assert snapshot.unreconciled_count == 0
    assert list(snapshot.positions.columns) == POSITION_COLUMNS
    assert ledgers[0].closed is True


def test_missing_marked_history_makes_current_equity_unavailable(monkeypatch, tmp_path) -> None:
    path = tmp_path / "ledger.db"
    path.write_bytes(b"")

    class _NoMark(_Ledger):
        def positions(self):
            return {
                "AAPL": {
                    "qty": Decimal("2.5"),
                    "avg_price": Decimal("100"),
                    "cost_basis": Decimal("250"),
                }
            }

    monkeypatch.setattr("src.account_dashboard._load_ledger", lambda _path: _NoMark())

    snapshot = load_account_snapshot(str(path))

    assert snapshot.available is True
    assert snapshot.cash == pytest.approx(40.0)
    assert snapshot.equity is None


def test_reconciliation_ok_must_be_boolean(monkeypatch, tmp_path) -> None:
    path = tmp_path / "ledger.db"
    path.write_bytes(b"")

    class _BadReport(_Ledger):
        def latest_snapshot(self):
            return {"snapshot_at": "2026-01-02T00:00:00Z", "reconciliation": {"ok": "true"}}

    monkeypatch.setattr("src.account_dashboard._load_ledger", lambda _path: _BadReport())

    snapshot = load_account_snapshot(str(path))

    assert snapshot.available is False
    assert "ok must be a bool" in snapshot.reason


def test_verified_performance_rejects_missing_and_irregular_history() -> None:
    missing = AccountSnapshot(path="x", available=True, reconciliation_ok=True)
    result = verified_performance(missing)
    assert result.available is False
    assert "marked, cash-flow-adjusted equity history" in result.reason

    history = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-04"], utc=True),
            "equity": [100.0, 101.0, 102.0],
            "cash_flow": [0.0, 0.0, 0.0],
        }
    )
    irregular = AccountSnapshot(
        path="x", available=True, reconciliation_ok=True, equity_history=history
    )
    result = verified_performance(irregular)
    assert result.available is False
    assert "cadence" in result.reason


def test_verified_performance_requires_clean_reconciliation() -> None:
    history = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"], utc=True
            ),
            "equity": [100.0, 101.0, 102.0, 103.0],
            "cash_flow": [0.0, 0.0, 0.0, 0.0],
        }
    )
    snapshot = AccountSnapshot(
        path="x",
        available=True,
        reconciliation_ok=False,
        equity_history=history,
    )

    result = verified_performance(snapshot)

    assert result.available is False
    assert "reconciliation" in result.reason


def test_verified_performance_uses_shared_metrics_for_fixed_cadence() -> None:
    history = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"], utc=True
            ),
            "equity": [100.0, 101.0, 103.0, 104.0],
            "cash_flow": [0.0, 0.0, 0.0, 0.0],
        }
    )
    snapshot = AccountSnapshot(
        path="x",
        available=True,
        reconciliation_ok=True,
        equity_history=history,
    )

    result = verified_performance(snapshot)

    assert result.available is True
    assert result.observations == 4
    assert result.total_return == pytest.approx(0.04, abs=1e-9)
    assert result.periods_per_year == pytest.approx(365.25 * 24.0 * 60.0 * 60.0 / 86400.0)


def test_actual_accounting_ledger_readonly_when_available(tmp_path) -> None:
    """Integration guard: use the real SQLite ledger, never a broker or fixture."""
    accounting = pytest.importorskip("src.accounting")
    ledger_cls = getattr(accounting, "AccountingLedger", None)
    assert ledger_cls is not None, "src.accounting.AccountingLedger must be published"

    from datetime import datetime, timezone
    from decimal import Decimal

    path = tmp_path / "ledger.db"
    scope = accounting.AccountScope(mode="paper", account_id="acct-real")
    ledger = ledger_cls(
        path,
        account_scope=scope,
        opening_cash=Decimal("1000"),
        start_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        empty_start_confirmed=True,
    )
    ledger.ingest_activities(
        [
            {
                "id": "fill-1",
                "activity_type": "FILL",
                "transaction_time": "2026-01-02T14:30:00Z",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "1",
                "price": "100",
            }
        ]
    )
    ledger.snapshot(
        broker_cash=Decimal("900"),
        broker_positions={"AAPL": {"qty": Decimal("1")}},
        captured_at=datetime(2026, 1, 3, tzinfo=timezone.utc),
    )
    ledger.close()

    snapshot = load_account_snapshot(str(path))

    assert snapshot.available is True
    assert snapshot.reconciliation_ok is True
