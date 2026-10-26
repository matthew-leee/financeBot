"""SPEC-W1-11 (P0-D): promotion evidence comes from reconciled ledger fill truth.

Every gate test here runs the real ``verify_promotion_evidence`` against a real
SQLite ``AccountingLedger`` (or a deliberately hostile fake artifact).  CSV trade
logs are advisory only: a fabricated ``trades_log.csv`` must never earn a
promotion.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.accounting import (
    AccountScope,
    AccountingConflictError,
    AccountingError,
    AccountingLedger,
    AccountingReadOnlyError,
)
from src.guardrails import (
    ALLOW_UNEARNED_PROMOTION_ENV,
    PromotionEvidenceError,
    verify_promotion_evidence,
)

NOW = datetime.now(timezone.utc)
START = NOW - timedelta(days=30)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ALLOW_UNEARNED_PROMOTION_ENV, raising=False)


# ---------------------------------------------------------------------------
# Ledger fixture helpers
# ---------------------------------------------------------------------------

def make_ledger(
    tmp_path,
    *,
    mode: str = "paper",
    account_id: str = "acct-1",
    name: str = "ledger.db",
    opening_cash: str = "100000",
) -> AccountingLedger:
    """Bootstrap a real paper/live ledger with an explicit empty opening state."""
    ledger = AccountingLedger(
        tmp_path / name,
        AccountScope(mode, account_id),
        Decimal(opening_cash),
        START,
        empty_start_confirmed=True,
    )
    return ledger


def fill(
    activity_id: str,
    *,
    side: str,
    price,
    at: datetime,
    qty: str = "1",
    symbol: str = "AAPL",
    reference_price=None,
) -> dict:
    payload = {
        "id": activity_id,
        "type": "FILL",
        "symbol": symbol,
        "side": side,
        "qty": qty,
        "price": str(price),
        "transaction_time": at.isoformat(),
    }
    if reference_price is not None:
        # Recorded at order arrival -- the only defensible slippage reference.
        payload["reference_price"] = str(reference_price)
    return payload


def round_trip_activities(
    pairs: int,
    *,
    profit: str = "1",
    entry_price: str = "100",
    at: datetime | None = None,
    high_slippage_fills: int = 0,
    high_slippage_bps: str = "30",
) -> list[dict]:
    """Build ``pairs`` buy/sell round trips with deterministic Decimal PnL.

    Each pair buys 1 @ ``entry_price`` and sells 1 @ ``entry_price + profit``,
    so realized PnL is exactly ``pairs * profit``.  ``high_slippage_fills`` of
    the *buy* fills are executed worse than their arrival reference price (a
    winner is never sold worse than reference, which would confound PnL with
    slippage in the tests).
    """
    base = at or (NOW - timedelta(hours=3))
    entry = Decimal(entry_price)
    exit_price = entry + Decimal(profit)
    slip_multiplier = Decimal("1") + Decimal(high_slippage_bps) / Decimal("10000")
    activities: list[dict] = []
    for i in range(pairs):
        bought_at = base + timedelta(seconds=60 * i)
        sold_at = bought_at + timedelta(seconds=30)
        buy_price = entry
        if i < high_slippage_fills:
            buy_price = entry * slip_multiplier
        activities.append(
            fill(
                f"buy-{i}",
                side="buy",
                price=buy_price,
                at=bought_at,
                reference_price=entry,
            )
        )
        activities.append(
            fill(
                f"sell-{i}",
                side="sell",
                price=exit_price,
                at=sold_at,
                reference_price=exit_price,
            )
        )
    return activities


def seed_round_trips(tmp_path, pairs: int, **kwargs) -> tuple[AccountingLedger, list[dict]]:
    ledger = make_ledger(tmp_path)
    activities = round_trip_activities(pairs, **kwargs)
    ledger.ingest_activities(activities)
    return ledger, activities


def gate(tmp_path, db_path, **overrides) -> None:
    kwargs = dict(
        trades_log_path=str(tmp_path / "no_trades.csv"),
        fills_log_path=str(tmp_path / "no_fills.csv"),
        risk_state_path=str(tmp_path / "no_risk_state.json"),
        accounting_db_path=str(db_path),
    )
    kwargs.update(overrides)
    verify_promotion_evidence("growth_live", **kwargs)


def _write_trades_log(path, rows: int, pnl: float = 10_000.0) -> str:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["timestamp", "ticker", "side", "price", "size", "pnl"],
        )
        writer.writeheader()
        for i in range(rows):
            writer.writerow(
                {
                    "timestamp": (NOW - timedelta(minutes=i + 1)).isoformat(),
                    "ticker": "AAPL",
                    "side": "sell",
                    "price": 100.0,
                    "size": 1.0,
                    "pnl": pnl,
                }
            )
    return str(path)


# ---------------------------------------------------------------------------
# The nine required promotion-evidence tests
# ---------------------------------------------------------------------------

def test_positive_ledger_passes(tmp_path, capsys):
    ledger, activities = seed_round_trips(tmp_path, pairs=26)
    assert len(activities) == 52
    ledger.close()

    gate(tmp_path, ledger.path)

    out = capsys.readouterr().out
    assert "Evidence gate PASSED" in out
    assert "52 accountable fill(s)" in out
    assert "accounting_ledger" in out
    assert str(ledger.path) in out


def test_negative_ledger_fails(tmp_path):
    ledger = make_ledger(tmp_path)
    # Buy high, sell low: realized PnL is negative. Every fill carries an arrival
    # reference price so ONLY the PnL verdict can fail this gate.
    ledger.ingest_activities(
        [
            fill(
                "buy-0",
                side="buy",
                price="110",
                at=NOW - timedelta(hours=2),
                reference_price="110",
            ),
            fill(
                "sell-0",
                side="sell",
                price="100",
                at=NOW - timedelta(hours=1),
                reference_price="100",
            ),
        ]
    )
    ledger.close()

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path, min_trades=1)
    message = str(exc.value)
    assert "net realized PnL is -10" in message
    assert "must be > 0" in message


def test_too_few_fills_fails(tmp_path):
    ledger, _ = seed_round_trips(tmp_path, pairs=24)  # 48 fills
    ledger.ingest_activities(
        [
            fill(
                "buy-extra",
                side="buy",
                price="100",
                at=NOW - timedelta(minutes=30),
                reference_price="100",
            )
        ]
    )  # 49 fills, one short of the default 50
    ledger.close()

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path)
    message = str(exc.value)
    assert "49 executed fill(s)" in message
    assert "(need >= 50)" in message


def test_missing_ledger_fails_closed(tmp_path):
    # A perfectly positive trades_log.csv must NOT substitute for a ledger.
    _write_trades_log(tmp_path / "trades_log.csv", rows=80)

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, tmp_path / "missing_ledger.db")
    message = str(exc.value)
    assert "accounting ledger unavailable" in message


def test_unreconciled_activity_fails(tmp_path):
    ledger, _ = seed_round_trips(tmp_path, pairs=2)
    ledger.ingest_activities(
        [
            {
                "id": "split-1",
                "type": "SPLIT",
                "symbol": "AAPL",
                "qty": "2",
                "transaction_time": (NOW - timedelta(minutes=45)).isoformat(),
            }
        ]
    )
    assert ledger.balances()["unreconciled_count"] == 1
    ledger.close()

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path, min_trades=1)
    message = str(exc.value)
    assert "unreconciled broker activities" in message
    assert "split-1" in message


def test_fabricated_trades_log_cannot_pass(tmp_path):
    log = _write_trades_log(tmp_path / "trades_log.csv", rows=80, pnl=10_000.0)

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(
            tmp_path,
            tmp_path / "missing_ledger.db",
            trades_log_path=log,
            fills_log_path=log,
        )
    message = str(exc.value)
    assert "accounting ledger unavailable" in message
    # The fabricated CSV's PnL never appears as accepted evidence.
    assert "10000" not in message
    assert "cumulative net PnL" not in message


def test_slippage_p95_gate(tmp_path):
    # 30 pairs = 60 fills; 6 buys (10%) slip 30bps -> nearest-rank p95 = 30bps.
    ledger, _ = seed_round_trips(
        tmp_path, pairs=30, high_slippage_fills=6, high_slippage_bps="30"
    )
    evidence = ledger.trading_evidence(min_trades=50)
    ledger.close()
    assert evidence.fill_count == 60
    assert evidence.slippage_bps_p95 == pytest.approx(30.0)
    assert evidence.reference_price_count == 60
    assert evidence.realized_pnl > 0  # only slippage may fail the gate

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path, max_slippage_bps_p95=25.0)
    assert "p95 arrival-reference fill slippage 30.0bps" in str(exc.value)

    # A budget above the measured p95 passes.
    verify_promotion_evidence(
        "growth_live",
        trades_log_path=str(tmp_path / "no_trades.csv"),
        fills_log_path=str(tmp_path / "no_fills.csv"),
        risk_state_path=str(tmp_path / "no_risk_state.json"),
        accounting_db_path=str(ledger.path),
        max_slippage_bps_p95=30.0,  # exactly at budget -> not greater -> pass
    )


def test_all_missing_reference_prices_fails_as_unverified(tmp_path):
    """No arrival reference price on any fill => slippage is UNVERIFIED, not 0bps.

    The reviewed gap: a qualifying ledger whose fills carry no
    ``reference_price`` used to pass with ``slippage p95 = n/a``, i.e. the silent
    zero-slippage assumption SPEC-W1-11 I4 forbids.
    """
    ledger = make_ledger(tmp_path)
    activities = round_trip_activities(pairs=26)
    for activity in activities:
        activity.pop("reference_price", None)
    ledger.ingest_activities(activities)
    evidence = ledger.trading_evidence(min_trades=50)
    ledger.close()

    assert evidence.fill_count == 52
    assert evidence.reference_price_count == 0
    assert evidence.missing_reference_price_count == 52
    assert evidence.slippage_bps_p95 is None
    assert evidence.realized_pnl > 0  # only the missing references may fail

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path)
    message = str(exc.value)
    assert "slippage p95 is unverified" in message
    assert "missing arrival reference_price on fills" in message
    assert "52 of 52 fill(s)" in message
    assert "never assumed 0bps" in message


def test_partially_missing_reference_prices_fails_as_unverified(tmp_path):
    """A single fill without an arrival reference still blocks the promotion."""
    ledger = make_ledger(tmp_path)
    activities = round_trip_activities(pairs=26)
    # 51 of 52 fills keep their reference; exactly one does not.
    activities[0].pop("reference_price", None)
    ledger.ingest_activities(activities)
    evidence = ledger.trading_evidence(min_trades=50)
    ledger.close()

    assert evidence.fill_count == 52
    assert evidence.reference_price_count == 51
    assert evidence.missing_reference_price_count == 1
    assert evidence.slippage_bps_p95 is not None  # measurable, but incomplete

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path)
    message = str(exc.value)
    assert "slippage p95 is unverified" in message
    assert "1 of 52 fill(s)" in message


def test_account_sync_attaches_arrival_reference_prices(tmp_path, monkeypatch):
    """Broker fills get the order-arrival reference from ``order_acks_log.csv``.

    Without this, real broker fills carry no reference price at all and the
    promotion gate could never measure slippage (SPEC-W1-11 gap). Matching by
    broker id, client id and (as a fallback) ticker+side+time proximity is
    covered, and an already-ingested activity is never re-hashed.
    """
    import config
    from src.account_sync import AccountActivitySync

    ack_path = tmp_path / "order_acks_log.csv"
    monkeypatch.setattr(config, "ORDER_ACK_LOG_PATH", str(ack_path))
    ack_path.write_text(
        "timestamp,client_order_id,broker_order_id,ticker,side,reference_price,size,status,reason\n"
        f"{(NOW - timedelta(minutes=5)).isoformat()},cid-1,broker-1,AAPL,buy,100.0,1,accepted,\n"
        f"{(NOW - timedelta(minutes=4)).isoformat()},cid-2,broker-2,AAPL,sell,101.0,1,accepted,\n"
        f"{(NOW - timedelta(minutes=3)).isoformat()},cid-3,,MSFT,buy,50.0,1,accepted,\n"
        f"{(NOW - timedelta(minutes=2)).isoformat()},cid-4,broker-4,MSFT,buy,1.0,1,rejected,nope\n",
        encoding="utf-8",
    )

    class _Client:
        id = "acct-1"

        def __init__(self, pages):
            self.pages = list(pages)

        def get_account(self):
            return self

        def get(self, path, data=None, **kwargs):
            return self.pages.pop(0) if self.pages else []

    page = {
        "activities": [
            {
                "id": "f1",
                "type": "FILL",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "1",
                "price": "100.5",
                "order_id": "broker-1",
                "transaction_time": (NOW - timedelta(minutes=5)).isoformat(),
            },
            {
                "id": "f2",
                "type": "FILL",
                "symbol": "AAPL",
                "side": "sell",
                "qty": "1",
                "price": "101",
                "client_order_id": "cid-2",
                "transaction_time": (NOW - timedelta(minutes=4)).isoformat(),
            },
            {
                # No ids: matched on ticker + side + time proximity.
                "id": "f3",
                "type": "FILL",
                "symbol": "MSFT",
                "side": "buy",
                "qty": "1",
                "price": "50",
                "transaction_time": (NOW - timedelta(minutes=3, seconds=5)).isoformat(),
            },
            {
                # Every MSFT buy ack within the window is a REJECTED order, so no
                # reference may be invented for this fill.
                "id": "f4",
                "type": "FILL",
                "symbol": "MSFT",
                "side": "sell",
                "qty": "1",
                "price": "49",
                "transaction_time": (NOW - timedelta(minutes=2)).isoformat(),
            },
        ]
    }

    ledger = make_ledger(tmp_path)
    sync = AccountActivitySync(
        client=_Client([page]),
        paper=True,
        ledger=ledger,
        min_delay_seconds=0,
        order_ack_path=str(ack_path),
    )
    result = sync.full_refresh()
    assert result.inserted == 4

    evidence = ledger.trading_evidence(min_trades=1)
    # f1 (broker id), f2 (client id) and f3 (ticker+side+time) are measured.
    assert evidence.reference_price_count == 3
    assert evidence.missing_reference_price_count == 1

    # The arrival reference prices are recorded per activity, with provenance.
    references = ledger.fill_references()
    assert set(references) == {"f1", "f2", "f3"}
    assert references["f1"]["reference_price"] == Decimal("100")
    assert references["f1"]["match_kind"] == "broker_order_id"
    assert references["f1"]["source"] == "order_acks_log"
    assert references["f2"]["match_kind"] == "client_order_id"
    assert references["f3"]["match_kind"] == "ticker_side_time"
    # The rejected ACK row never became a reference for any fill.
    assert "f4" not in references

    # The immutable broker payload is untouched: no reference was injected into
    # raw_json (so the payload hash and idempotent re-sync semantics survive).
    rows = ledger._load_transactions()
    by_id = {row["activity_id"]: row for row in rows}
    assert "reference_price" not in json.loads(by_id["f1"]["raw_json"])

    # Re-syncing the same page stays idempotent instead of conflicting on the
    # (now enriched) payload hash.
    again = AccountActivitySync(
        client=_Client([page]),
        paper=True,
        ledger=ledger,
        min_delay_seconds=0,
        order_ack_path=str(ack_path),
    ).full_refresh()
    assert again.duplicates == 4
    assert again.inserted == 0
    assert ledger.fill_references()["f1"]["reference_price"] == Decimal("100")
    ledger.close()


def test_ledger_opened_readonly(tmp_path):
    ledger, _ = seed_round_trips(tmp_path, pairs=26)
    db_path = ledger.path
    ledger.close()
    before = db_path.read_bytes()

    readonly = AccountingLedger.open_readonly(db_path)
    try:
        assert readonly.summary()["readonly"] is True
        with pytest.raises(AccountingReadOnlyError):
            readonly.ingest_activities(
                [fill("nope", side="buy", price="1", at=NOW)]
            )
        with pytest.raises(AccountingReadOnlyError):
            readonly.snapshot(Decimal("1"), [])
        for statement in (
            "INSERT INTO metadata(key, value) VALUES('x', 'y')",
            "UPDATE metadata SET value = 'z' WHERE key = 'schema_version'",
            "DELETE FROM activities",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                readonly._conn.execute(statement)
    finally:
        readonly.close()

    assert db_path.read_bytes() == before
    with pytest.raises(AccountingError):
        AccountingLedger.open_readonly(db_path, scope=AccountScope("live", "acct-1"))

    # The gate itself still works through a read-only handle.
    gate(tmp_path, db_path)


def test_promotion_uses_decimal_and_exact_threshold(tmp_path):
    # A single positive trade worth exactly 1e-8 must pass...
    tiny = make_ledger(tmp_path, name="tiny.db")
    tiny.ingest_activities(
        [
            fill(
                "buy",
                side="buy",
                price="10",
                at=NOW - timedelta(hours=2),
                reference_price="10",
            ),
            fill(
                "sell",
                side="sell",
                price="10.00000001",
                at=NOW - timedelta(hours=1),
                reference_price="10.00000001",
            ),
        ]
    )
    evidence = tiny.trading_evidence(min_trades=1)
    assert evidence.realized_pnl == Decimal("0.00000001")
    assert isinstance(evidence.realized_pnl, Decimal)
    tiny.close()
    gate(tmp_path, tiny.path, min_trades=1)

    # ...while exactly zero must fail (no float epsilon slack).
    flat = make_ledger(tmp_path, name="flat.db")
    flat.ingest_activities(
        [
            fill(
                "buy",
                side="buy",
                price="10",
                at=NOW - timedelta(hours=2),
                reference_price="10",
            ),
            fill(
                "sell",
                side="sell",
                price="10",
                at=NOW - timedelta(hours=1),
                reference_price="10",
            ),
        ]
    )
    assert flat.trading_evidence(min_trades=1).realized_pnl == Decimal("0")
    flat.close()
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, flat.path, min_trades=1)
    assert "net realized PnL is 0" in str(exc.value)


# ---------------------------------------------------------------------------
# Negative / adversarial
# ---------------------------------------------------------------------------

def test_corrupt_ledger_fails_closed_with_readable_message(tmp_path):
    db_path = tmp_path / "ledger.db"
    db_path.write_bytes(b"\x00\x01not a sqlite database\xff" * 64)

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, db_path)
    message = str(exc.value)
    assert "accounting ledger unavailable" in message
    assert str(db_path) in message
    assert "audit_account.py" in message


def test_wrong_account_scope_fails(tmp_path):
    live = make_ledger(tmp_path, mode="live")  # process is paper (config.PAPER)
    live.ingest_activities(round_trip_activities(pairs=30))
    live.close()

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, live.path)
    message = str(exc.value)
    assert "bound to 'live' scope" in message
    assert "configured for 'paper'" in message


def test_future_dated_fills_fail_closed(tmp_path):
    ledger = make_ledger(tmp_path)
    future = NOW + timedelta(days=2)
    ledger.ingest_activities(
        [
            fill("buy", side="buy", price="100", at=future, reference_price="100"),
            fill(
                "sell",
                side="sell",
                price="101",
                at=future + timedelta(minutes=1),
                reference_price="101",
            ),
        ]
    )
    evidence = ledger.trading_evidence(min_trades=1)
    assert "future_dated_fill" in evidence.reconciliation_gaps
    ledger.close()

    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path, min_trades=1)
    assert "future_dated_fill" in str(exc.value)


def test_conflicting_duplicate_activity_is_a_promotion_failure(tmp_path, monkeypatch):
    ledger, activities = seed_round_trips(tmp_path, pairs=26)
    # A reused activity id with a changed payload is an immutable-fact conflict.
    with pytest.raises(AccountingConflictError):
        ledger.ingest_activities(
            [fill("buy-0", side="buy", price="99", at=NOW - timedelta(hours=3))]
        )
    ledger.close()

    # The gate maps a ledger conflict into a promotion failure (never a pass).
    def _raise_conflict(self, **_kwargs):
        raise AccountingConflictError("activity id 'buy-0' was reused with a changed payload.")

    monkeypatch.setattr(AccountingLedger, "trading_evidence", _raise_conflict)
    with pytest.raises(PromotionEvidenceError) as exc:
        gate(tmp_path, ledger.path)
    message = str(exc.value)
    assert "could not be replayed" in message
    assert "changed payload" in message


# ---------------------------------------------------------------------------
# Advisory CSV cross-check (never evidence)
# ---------------------------------------------------------------------------

def test_csv_rows_are_advisory_warning_only(tmp_path, capsys):
    ledger, _ = seed_round_trips(tmp_path, pairs=26)
    ledger.close()
    log = _write_trades_log(tmp_path / "trades_log.csv", rows=80)

    gate(tmp_path, ledger.path, trades_log_path=log)

    out = capsys.readouterr().out
    assert "Evidence gate PASSED" in out
    assert "advisory only" in out
    assert "NOT used as promotion evidence" in out
