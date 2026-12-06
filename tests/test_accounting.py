"""Tests for immutable fill-truth accounting and deterministic replay."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.accounting import (
    SCHEMA_VERSION,
    AccountScope,
    AccountingConflictError,
    AccountingError,
    AccountingLedger,
    AccountingMetadataError,
    AccountingReadOnlyError,
    AccountingValidationError,
    TradingEvidence,
    canonical_symbol,
)


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def activity(activity_id: str, activity_type: str, **values):
    payload = {"id": activity_id, "type": activity_type}
    payload.update(values)
    return payload


def fill(activity_id: str, symbol="AAPL", side="buy", qty="1", price="10", at="2026-01-02T15:00:00Z", **extra):
    return activity(
        activity_id,
        "FILL",
        symbol=symbol,
        side=side,
        qty=qty,
        price=price,
        transaction_time=at,
        **extra,
    )


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "ledger.db"
    value = AccountingLedger(
        path,
        AccountScope("paper", "acct-1"),
        Decimal("1000"),
        START,
        empty_start_confirmed=True,
        strategy_fingerprint="strategy-v1",
        config_fingerprint="config-v1",
    )
    yield value
    value.close()


def test_requires_explicit_empty_start_confirmation(tmp_path):
    with pytest.raises(AccountingMetadataError, match="empty_start_confirmed"):
        AccountingLedger(
            tmp_path / "ledger.db",
            AccountScope("paper", "acct-1"),
            Decimal("1000"),
            START,
        )


def test_scope_is_immutable_and_mismatch_is_rejected(ledger, tmp_path):
    with pytest.raises(AccountingMetadataError, match="scope mismatch"):
        AccountingLedger.open_existing(ledger.path)
        AccountingLedger(
            ledger.path,
            AccountScope("live", "acct-1"),
        )


def test_open_existing_does_not_bootstrap(tmp_path):
    with pytest.raises(AccountingMetadataError):
        AccountingLedger.open_existing(tmp_path / "missing.db")


def test_partial_fills_create_lots_and_date_only_coin_fee_replays_deterministically(ledger):
    first = ledger.ingest_activities(
        [
            fill("b1", symbol="BTCUSD", qty="1", price="100"),
            fill("b2", symbol="BTC/USD", qty="1", price="200", at="2026-01-03T15:00:00Z"),
            activity("cfee", "CFEE", symbol="BTCUSD", date="2026-01-02", qty="0.25"),
        ]
    )
    assert first.inserted == 3
    position = ledger.positions()["BTC/USD"]
    assert position["qty"] == Decimal("1.75")
    assert position["acquired_at"] == datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)

    reversal = ledger.ingest_activities([])
    assert reversal.inserted == 0
    assert ledger.positions()["BTC/USD"]["qty"] == Decimal("1.75")


def test_late_date_only_fee_does_not_oversell_when_page_order_is_reversed(ledger):
    ledger.ingest_activities([fill("buy", symbol="BTCUSD", qty="1", price="100")])
    ledger.ingest_activities(
        [activity("fee", "CFEE", symbol="BTC/USD", date="2025-12-31", qty="0.5")]
    )

    assert ledger.positions()["BTC/USD"]["qty"] == Decimal("0.5")
    reasons = ledger.unreconciled_activities()[0]["reasons"]
    assert "coin_fee_exceeds_replayed_inventory" not in reasons


def test_changed_duplicate_payload_is_rejected_atomically(ledger):
    ledger.ingest_activities([fill("same", symbol="AAPL", qty="1", price="10")])
    with pytest.raises(AccountingConflictError, match="changed payload"):
        ledger.ingest_activities([fill("same", symbol="AAPL", qty="2", price="10")])
    assert ledger.positions()["AAPL"]["qty"] == Decimal("1")


def test_malformed_batch_rolls_back_entire_batch(ledger):
    with pytest.raises(AccountingValidationError):
        ledger.ingest_activities(
            [
                fill("good", symbol="AAPL", qty="1", price="10"),
                fill("bad", symbol="AAPL", qty="0", price="10"),
            ]
        )
    assert ledger.positions() == {}
    assert ledger.balances()["cash"] == Decimal("1000")


def test_cash_fees_dividends_interest_deposits_and_withdrawals(ledger):
    ledger.ingest_activities(
        [
            activity("fee", "FEE", transaction_time="2026-01-02T12:00:00Z", amount="1.25"),
            activity("div", "DIV", transaction_time="2026-01-02T12:01:00Z", amount="2.50"),
            activity("int", "INT", transaction_time="2026-01-02T12:02:00Z", amount="0.25"),
            activity("dep", "DEP", transaction_time="2026-01-02T12:03:00Z", amount="100"),
            activity("wd", "WD", transaction_time="2026-01-02T12:04:00Z", amount="10"),
        ]
    )
    balances = ledger.balances()
    assert balances["cash"] == Decimal("1091.50")
    assert balances["fees_paid"] == Decimal("1.25")


def test_unknown_and_corporate_action_activities_are_flagged_not_zeroed(ledger):
    result = ledger.ingest_activities(
        [
            activity(
                "split",
                "SPLIT",
                transaction_time="2026-01-02T12:00:00Z",
                symbol="AAPL",
                qty="2",
            )
        ]
    )
    assert result.unreconciled == 1
    flagged = ledger.unreconciled_activities()
    assert flagged[0]["activity_id"] == "split"
    assert "unknown_or_corporate_action" in flagged[0]["reasons"]
    assert ledger.balances()["cash"] == Decimal("1000")


def test_coin_fee_without_conversion_is_explicitly_unvalued(ledger):
    ledger.ingest_activities(
        [
            fill("buy", symbol="BTCUSD", qty="1", price="100"),
            activity("cfee", "CFEE", symbol="BTC/USD", date="2026-01-02", qty="0.1"),
        ]
    )
    balances = ledger.balances()
    assert balances["fee_valuation_unavailable_count"] == 1
    assert balances["fees_paid"] == Decimal("0")
    assert balances["equity_market_value"] is None


def test_validation_rejects_nonpositive_fill_and_naive_time(ledger):
    with pytest.raises(AccountingValidationError, match="positive"):
        ledger.ingest_activities([fill("bad", qty="0", price="10")])
    with pytest.raises(AccountingValidationError, match="timezone"):
        ledger.ingest_activities([fill("bad-time", at="2026-01-02T15:00:00")])


def test_reconciliation_is_explicit_and_snapshot_is_readable(ledger):
    ledger.ingest_activities(
        [
            fill("buy", symbol="AAPL", qty="1", price="10"),
            activity("dep", "DEP", transaction_time="2026-01-02T12:00:00Z", amount="100"),
        ]
    )
    report = ledger.reconcile(Decimal("1090"), [{"symbol": "AAPL", "qty": "1"}])
    assert report.ok is True
    snapshot = ledger.snapshot(Decimal("1090"), [{"symbol": "AAPL", "qty": "1"}])
    assert snapshot["reconciliation"]["ok"] is True
    assert snapshot["snapshot_at"].endswith("Z")

    readonly = AccountingLedger.open_readonly(ledger.path)
    assert readonly.report()["scope"]["account_id"] == "acct-1"
    with pytest.raises(AccountingReadOnlyError):
        readonly.ingest_activities([])


def test_duplicate_same_payload_is_idempotent_and_restart_preserves_state(ledger):
    payload = [fill("buy", symbol="AAPL", qty="1", price="10")]
    assert ledger.ingest_activities(payload).inserted == 1
    assert ledger.ingest_activities(payload).duplicates == 1
    path = ledger.path
    ledger.close()
    reopened = AccountingLedger.open_existing(path)
    assert reopened.positions()["AAPL"]["qty"] == Decimal("1")
    reopened.close()


def test_canonical_symbol_aliases():
    assert canonical_symbol("btcusd") == "BTC/USD"
    assert canonical_symbol("BTC/USDT") == "BTC/USDT"


# ---------------------------------------------------------------------------
# Read-only opening (promotion gates must never mutate the ledger)
# ---------------------------------------------------------------------------

def test_open_readonly_rejects_missing_corrupt_and_schema_mismatch(tmp_path, ledger):
    with pytest.raises(AccountingError):
        AccountingLedger.open_readonly(tmp_path / "missing.db")

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite database" * 32)
    with pytest.raises(AccountingError):
        AccountingLedger.open_readonly(corrupt)

    path = ledger.path
    table = tmp_path / "wrong_schema.db"
    table.write_bytes(path.read_bytes())
    connection = sqlite3.connect(str(table))
    try:
        connection.execute(
            "UPDATE metadata SET value = ? WHERE key = 'schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(AccountingError, match="schema version"):
        AccountingLedger.open_readonly(table)


def test_open_readonly_enforces_scope_and_never_writes(ledger):
    ledger.ingest_activities([fill("buy", symbol="AAPL", qty="1", price="10")])
    before = ledger.path.read_bytes()

    with pytest.raises(AccountingMetadataError, match="scope mismatch"):
        AccountingLedger.open_readonly(ledger.path, scope=AccountScope("live", "acct-1"))

    readonly = AccountingLedger.open_readonly(
        ledger.path, scope=AccountScope("paper", "acct-1")
    )
    try:
        assert readonly.summary()["readonly"] is True
        with pytest.raises(AccountingReadOnlyError):
            readonly.ingest_activities([])
        for statement in (
            "INSERT INTO metadata(key, value) VALUES('x', 'y')",
            "UPDATE activities SET activity_type = 'FEE'",
            "DELETE FROM transactions",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                readonly._conn.execute(statement)
    finally:
        readonly.close()
    assert ledger.path.read_bytes() == before


# ---------------------------------------------------------------------------
# trading_evidence(): promotion-grade, Decimal, fail-visible
# ---------------------------------------------------------------------------

def test_trading_evidence_net_pnl_is_decimal_and_fee_aware(ledger):
    ledger.ingest_activities(
        [
            fill("buy", qty="1", price="10", fees="0.5"),
            fill("sell", side="sell", qty="1", price="11", at="2026-01-03T15:00:00Z"),
        ]
    )
    evidence = ledger.trading_evidence(min_trades=2)

    assert isinstance(evidence, TradingEvidence)
    assert evidence.pnl_source == "accounting_ledger"
    assert isinstance(evidence.realized_pnl, Decimal)
    # 11 - 10 realized, minus the 0.50 embedded fill fee.
    assert evidence.realized_pnl == Decimal("0.5")
    assert evidence.fill_count == 2
    assert evidence.unreconciled_count == 0
    assert evidence.reconciliation_gaps == ()
    assert evidence.window_start == datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc)
    assert evidence.window_end == datetime(2026, 1, 3, 15, 0, tzinfo=timezone.utc)
    evidence.to_dict()  # serializable for dashboards/reports


def test_trading_evidence_slippage_uses_reference_price_and_excludes_missing(ledger):
    ledger.ingest_activities(
        [
            fill("b1", price="100", reference_price="100"),
            fill("b2", price="100.5", reference_price="100"),
            fill("b3", price="100"),  # no arrival reference -> excluded, not 0bps
        ]
    )
    evidence = ledger.trading_evidence()

    assert evidence.fill_count == 3
    assert evidence.reference_price_count == 2
    assert evidence.slippage_bps_p95 == pytest.approx(50.0)
    assert evidence.realized_pnl == Decimal("0")


def test_trading_evidence_flags_future_dated_fills(ledger):
    future = datetime.now(timezone.utc) + timedelta(days=2)
    ledger.ingest_activities([fill("future", price="100", at=future.isoformat())])

    evidence = ledger.trading_evidence(min_trades=1)
    assert "future_dated_fill" in evidence.reconciliation_gaps
    assert evidence.window_end is not None and evidence.window_end > datetime.now(timezone.utc)

    # ... and a caller-supplied clock sees the same fill as historical.
    later = future + timedelta(days=1)
    assert "future_dated_fill" not in ledger.trading_evidence(now=later).reconciliation_gaps


def test_trading_evidence_reports_unreconciled_and_count_gaps(ledger):
    ledger.ingest_activities(
        [
            activity(
                "split",
                "SPLIT",
                transaction_time="2026-01-02T12:00:00Z",
                symbol="AAPL",
                qty="2",
            )
        ]
    )
    evidence = ledger.trading_evidence(min_trades=5)

    assert evidence.fill_count == 0
    assert evidence.unreconciled_count == 1
    assert "no_fills" in evidence.reconciliation_gaps
    assert "unreconciled_activity:split" in evidence.reconciliation_gaps
    assert evidence.slippage_bps_p95 is None

    ledger.ingest_activities([fill("buy", price="10")])
    insufficient = ledger.trading_evidence(min_trades=5)
    assert insufficient.fill_count == 1
    assert "insufficient_fills" in insufficient.reconciliation_gaps
    assert "no_fills" not in insufficient.reconciliation_gaps


def test_trading_evidence_rejects_invalid_inputs(ledger):
    with pytest.raises(AccountingValidationError):
        ledger.trading_evidence(min_trades=-1)
    with pytest.raises(AccountingValidationError):
        ledger.trading_evidence(now=datetime(2026, 1, 1))  # naive clock


def test_alpaca_cfee_negative_coin_qty_and_symbolless_usd_fee(ledger):
    # SPEC-W6-06: both live Alpaca CFEE shapes in one deterministic ledger.
    ledger.ingest_activities(
        [fill("buy", symbol="BTCUSD", qty="1", price="100")]
    )
    # (a) Non-USD coin fee: negative qty debit with price valuation.
    ledger.ingest_activities(
        [
            activity(
                "alpaca-coin-fee",
                "CFEE",
                symbol="BTCUSD",
                date="2026-12-04",
                qty="-0.000051105",
                price="44789.67",
                currency="USD",
                net_amount="0",
            )
        ]
    )
    expected_coin_fee = Decimal("0.000051105") * Decimal("44789.67")
    position = ledger.positions()["BTC/USD"]
    assert position["qty"] == Decimal("1") - Decimal("0.000051105")
    balances = ledger.balances()
    assert balances["fees_paid"] == expected_coin_fee
    assert balances["fee_valuation_unavailable_count"] == 0
    assert balances["cash"] == Decimal("900")

    # (b) USD cash crypto fee: no symbol, no qty, USD net_amount books as cash.
    ledger.ingest_activities(
        [
            activity(
                "alpaca-usd-fee",
                "CFEE",
                date="2026-12-04",
                net_amount="-2.76",
                currency="USD",
            )
        ]
    )
    balances = ledger.balances()
    assert balances["cash"] == Decimal("900") - Decimal("2.76")
    assert balances["fees_paid"] == expected_coin_fee + Decimal("2.76")
    assert ledger.positions()["BTC/USD"]["qty"] == Decimal("1") - Decimal(
        "0.000051105"
    )

    # (c) Zero fee qty is never a silent no-op.
    with pytest.raises(AccountingValidationError, match="non-zero"):
        ledger.ingest_activities(
            [
                activity(
                    "zero-fee",
                    "CFEE",
                    symbol="BTCUSD",
                    date="2026-12-04",
                    qty="0",
                    price="44789.67",
                    currency="USD",
                )
            ]
        )

    # (d) Non-USD coin fee without a symbol must still fail closed.
    with pytest.raises(AccountingValidationError, match="has no symbol"):
        ledger.ingest_activities(
            [
                activity(
                    "missing-symbol",
                    "CFEE",
                    date="2026-12-04",
                    qty="0.001",
                    currency="EUR",
                )
            ]
        )
