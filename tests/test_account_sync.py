"""Offline tests for the read-only Alpaca activity sync layer."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.account_sync import AccountActivitySync, AccountSyncError, namespaced_db_path
from src.accounting import AccountScope, AccountingLedger


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeAccount:
    id = "acct-1"
    cash = "1090"
    equity = "1090"
    buying_power = "1090"


class FakeClient:
    def __init__(self, pages, *, positions=None, fail_on=None):
        self.pages = list(pages)
        self.positions_payload = positions or []
        self.fail_on = set(fail_on or [])
        self.gets = []
        self.mutations = []

    def get_account(self):
        if "account" in self.fail_on:
            raise TimeoutError("429")
        return FakeAccount()

    def get(self, path, data=None, **kwargs):
        self.gets.append((path, dict(data or {})))
        if "activities" in self.fail_on:
            raise TimeoutError("429")
        if not self.pages:
            return []
        return self.pages.pop(0)

    def get_all_positions(self):
        return list(self.positions_payload)

    def submit_order(self, request):
        self.mutations.append("submit")
        raise AssertionError("sync must never submit orders")

    def cancel_orders(self):
        self.mutations.append("cancel")
        raise AssertionError("sync must never cancel orders")


def make_ledger(tmp_path):
    return AccountingLedger(
        tmp_path / "ledger.db",
        AccountScope("paper", "acct-1"),
        Decimal("1000"),
        START,
        empty_start_confirmed=True,
    )


def test_full_refresh_paginates_in_order_and_is_idempotent(tmp_path):
    ledger = make_ledger(tmp_path)
    pages = [
            {
                "activities": [
                    {
                        "id": "a1",
                        "type": "FILL",
                        "symbol": "BTCUSD",
                        "side": "buy",
                        "qty": "1",
                        "price": "10",
                        "transaction_time": "2026-01-02T12:00:00Z",
                    }
                ],
                "next_page_token": "a1",
            },
            {
                "activities": [
                    {
                        "id": "a2",
                        "type": "DEP",
                        "amount": "100",
                        "transaction_time": "2026-01-03T12:00:00Z",
                    }
                ]
            },
        ]
    client = FakeClient(pages)
    sync = AccountActivitySync(client=client, paper=True, ledger=ledger, min_delay_seconds=0)

    first = sync.full_refresh(page_size=1)
    second = AccountActivitySync(
        client=FakeClient(pages), paper=True, ledger=ledger, min_delay_seconds=0
    ).full_refresh(page_size=1)

    assert first.complete is True
    assert first.inserted == 2
    assert first.pages == 2
    assert second.duplicates == 2
    assert client.gets[0][0] == "/account/activities"
    assert client.gets[0][1]["direction"] == "asc"
    assert client.mutations == []


def test_repeated_page_is_rejected(tmp_path):
    ledger = make_ledger(tmp_path)
    page = {
        "activities": [{"id": "a1", "type": "DEP", "amount": "1", "transaction_time": "2026-01-02T00:00:00Z"}],
        "next_page_token": "same",
    }
    client = FakeClient([page, page, page])
    sync = AccountActivitySync(client=client, paper=True, ledger=ledger, min_delay_seconds=0)
    with pytest.raises(AccountSyncError, match="repeated|token"):
        sync.full_refresh(page_size=1)


def test_activity_fetch_failure_is_explicit(tmp_path):
    ledger = make_ledger(tmp_path)
    client = FakeClient([], fail_on={"activities"})
    sync = AccountActivitySync(client=client, paper=True, ledger=ledger, min_delay_seconds=0)
    with pytest.raises(AccountSyncError, match="account_activities"):
        sync.full_refresh()
    assert ledger.ingest_activities([]).inserted == 0


def test_scope_mismatch_between_broker_and_ledger_is_rejected(tmp_path):
    ledger = make_ledger(tmp_path)
    client = FakeClient([])
    with pytest.raises(AccountSyncError):
        AccountActivitySync(client=client, paper=False, ledger=ledger, min_delay_seconds=0)
    with pytest.raises(AccountSyncError):
        AccountActivitySync(
            client=client, paper=True, ledger=ledger, min_delay_seconds=0
        ).verify_ledger(AccountScope("paper", "other-account"))


def test_successful_read_only_reconciliation(tmp_path):
    ledger = make_ledger(tmp_path)
    ledger.ingest_activities(
        [
            {
                "id": "a1",
                "type": "FILL",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "1",
                "price": "10",
                "transaction_time": "2026-01-02T12:00:00Z",
            },
            {
                "id": "a2",
                "type": "DEP",
                "amount": "100",
                "transaction_time": "2026-01-02T12:01:00Z",
            },
        ]
    )
    client = FakeClient([], positions=[{"symbol": "AAPL", "qty": "1"}])
    sync = AccountActivitySync(client=client, paper=True, ledger=ledger, min_delay_seconds=0)

    report = sync.sync_reconciliation()

    assert report.ok is True
    assert report.cash_ok is True
    assert report.positions_ok is True
    assert report.cash_delta == Decimal("0")


def test_account_identity_is_namespaced_by_paper_live_and_account(tmp_path):
    scope = AccountScope("paper", "abc/123")
    path = str(tmp_path / "audit.db")
    resolved = namespaced_db_path(path, scope)
    assert "paper-abc_123" in resolved
    assert resolved != path


def test_audit_account_print_human_formats_scope_mode_cleanly(capsys):
    """SPEC-W6-07: audit_account._print_human reads AccountScope.to_dict()['mode']."""
    import audit_account

    payload = {
        "sync": {
            "pages": 1,
            "activities": 2,
            "inserted": 2,
            "duplicates": 0,
            "unreconciled": 0,
        },
        "reconciliation": {
            "ok": True,
            "cash_ok": True,
            "positions_ok": True,
            "cash_delta": "0",
            "issues": [],
            "unreconciled_activities": [],
        },
        "account": {
            "scope": AccountScope("paper", "acct-42").to_dict(),
            "balances": {
                "cash": "100000",
                "equity_basis": "100000",
                "realized_pnl": "0",
                "unreconciled_count": 0,
            },
        },
    }
    audit_account._print_human(payload)
    out = capsys.readouterr().out
    assert "account: mode=paper paper=True id=acct-42" in out
