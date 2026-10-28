from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import config
from src.accounting import AccountScope, AccountingLedger
from src.guardrails import (
    PromotionEvidenceError,
    can_open_new_position,
    check_circuit_breaker,
    clamp_position_size,
    record_equity_anchor,
    verify_promotion_evidence,
)


def test_position_sizing_clamps_oversized_trade_to_max_notional() -> None:
    requested_notional = 10.00
    price = 2.00

    qty = clamp_position_size(requested_notional, price)

    assert qty == 2.5
    assert qty * price == config.MAX_POSITION_SIZE


def test_position_sizing_rejects_invalid_prices() -> None:
    assert clamp_position_size(10.00, 0.0) == 0.0
    assert clamp_position_size(10.00, -1.0) == 0.0


def test_max_open_positions_guard() -> None:
    assert can_open_new_position(config.MAX_OPEN_POSITIONS - 1) is True
    assert can_open_new_position(config.MAX_OPEN_POSITIONS) is False


def test_daily_loss_circuit_breaker_triggers_sys_exit(tmp_path, monkeypatch) -> None:
    state_path = tmp_path / "bot_state.json"
    monkeypatch.setattr(config, "STATE_PATH", str(state_path))

    record_equity_anchor(100.00)

    with pytest.raises(SystemExit) as exc_info:
        check_circuit_breaker(100.00 + config.DAILY_LOSS_LIMIT - 0.01)

    assert exc_info.value.code == 1


def test_daily_loss_circuit_breaker_allows_non_breach(tmp_path, monkeypatch) -> None:
    state_path = tmp_path / "bot_state.json"
    monkeypatch.setattr(config, "STATE_PATH", str(state_path))

    record_equity_anchor(100.00)

    check_circuit_breaker(100.00 + config.DAILY_LOSS_LIMIT + 0.01)


# ---------------------------------------------------------------------------
# F6 / SPEC-W2-05 I3: the promotion gate requires the carry/trading split
# ---------------------------------------------------------------------------


def _profitable_ledger(tmp_path) -> AccountingLedger:
    """A real paper ledger with one clean, profitable round trip (promotable)."""
    start = datetime.now(timezone.utc) - timedelta(days=30)
    ledger = AccountingLedger(
        tmp_path / "guardrail_ledger.db",
        AccountScope("paper", "acct-1"),
        Decimal("100000"),
        start,
        empty_start_confirmed=True,
    )
    bought_at = datetime.now(timezone.utc) - timedelta(hours=2)
    sold_at = bought_at + timedelta(seconds=30)
    ledger.ingest_activities(
        [
            {
                "id": "buy-1",
                "type": "FILL",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "1",
                "price": "100",
                "reference_price": "100",
                "transaction_time": bought_at.isoformat(),
            },
            {
                "id": "sell-1",
                "type": "FILL",
                "symbol": "AAPL",
                "side": "sell",
                "qty": "1",
                "price": "110",
                "reference_price": "110",
                "transaction_time": sold_at.isoformat(),
            },
        ]
    )
    return ledger


class _EvidenceProxy:
    """Evidence double that can OMIT a field (F6: ``absent != zero``).

    ``drop`` raises ``AttributeError`` for the named fields, so ``getattr``
    falls back to its default exactly like a refactored ``TradingEvidence`` that
    no longer carries the split would. ``override`` replaces a field value
    (used for non-finite / inconsistent splits).
    """

    def __init__(self, base, *, drop=(), override=None) -> None:
        self._base = base
        self._drop = set(drop)
        self._override = dict(override or {})

    def __getattr__(self, name):
        if name in self._drop:
            raise AttributeError(name)
        if name in self._override:
            return self._override[name]
        return getattr(self._base, name)


def _run_gate(
    monkeypatch,
    tmp_path,
    *,
    drop=(),
    override=None,
) -> None:
    """Run the REAL promotion gate over evidence with a mutated split."""
    ledger = _profitable_ledger(tmp_path)
    db_path = ledger.path
    base = ledger.trading_evidence(min_trades=1)
    ledger.close()
    assert base.realized_pnl == Decimal("10")  # AAPL: bought 100, sold 110

    proxy = _EvidenceProxy(base, drop=drop, override=override)

    def _evidence(self, *, min_trades=0, now=None):
        return proxy

    monkeypatch.setattr(AccountingLedger, "trading_evidence", _evidence)
    verify_promotion_evidence(
        "growth_live",
        trades_log_path=str(tmp_path / "no_trades.csv"),
        fills_log_path=str(tmp_path / "no_fills.csv"),
        risk_state_path=str(tmp_path / "no_risk_state.json"),
        min_trades=1,
        accounting_db_path=str(db_path),
    )


def test_promotion_gate_passes_with_a_verified_carry_split(
    monkeypatch, tmp_path
) -> None:
    """Control: a complete carry/trading/total split does not block promotion."""
    _run_gate(
        monkeypatch,
        tmp_path,
        override={
            "realized_pnl": Decimal("10"),
            "trading_pnl": Decimal("10"),
            "carry_pnl": Decimal("0.00"),
            "total_pnl": Decimal("10"),
        },
    )


@pytest.mark.parametrize(
    "dropped",
    [
        ("carry_pnl",),
        ("trading_pnl",),
        ("total_pnl",),
        ("carry_pnl", "trading_pnl", "total_pnl"),
    ],
)
def test_promotion_gate_rejects_an_unverified_pnl_split(
    monkeypatch, tmp_path, dropped
) -> None:
    """F6: a missing split field is UNVERIFIED -- never treated as zero.

    The old defaults (``carry_pnl -> 0``, ``trading_pnl -> realized_pnl``) plus
    the ``total_pnl is not None`` guard let an evidence object that simply
    omitted the split pass the gate, so SGOV carry could have been folded into
    trading alpha unnoticed (SPEC-W2-05 I3).
    """
    with pytest.raises(PromotionEvidenceError) as exc_info:
        _run_gate(monkeypatch, tmp_path, drop=dropped)

    message = str(exc_info.value)
    assert "carry/trading PnL split is unverified" in message
    for field in dropped:
        assert f"{field}=" in message
    assert "SPEC-W2-05 I3" in message


@pytest.mark.parametrize("raw", [Decimal("NaN"), Decimal("Infinity")])
def test_promotion_gate_rejects_a_non_finite_pnl_split(
    monkeypatch, tmp_path, raw
) -> None:
    """A non-finite split value is unverified evidence, not a valid number."""
    with pytest.raises(PromotionEvidenceError) as exc_info:
        _run_gate(
            monkeypatch,
            tmp_path,
            override={
                "trading_pnl": Decimal("10"),
                "carry_pnl": raw,
                "total_pnl": Decimal("10"),
            },
        )
    assert "carry/trading PnL split is unverified" in str(exc_info.value)


def test_promotion_gate_rejects_an_inconsistent_carry_split(
    monkeypatch, tmp_path
) -> None:
    """``total_pnl`` MUST equal ``trading_pnl + carry_pnl``."""
    with pytest.raises(PromotionEvidenceError) as exc_info:
        _run_gate(
            monkeypatch,
            tmp_path,
            override={
                "trading_pnl": Decimal("10"),
                "carry_pnl": Decimal("5"),
                "total_pnl": Decimal("10"),  # should be 15
            },
        )
    assert "carry/trading PnL split is inconsistent" in str(exc_info.value)


def test_promotion_gate_rejects_carry_folded_into_trading_pnl(
    monkeypatch, tmp_path
) -> None:
    """``trading_pnl`` MUST equal ``realized_pnl`` (carry is not alpha)."""
    with pytest.raises(PromotionEvidenceError) as exc_info:
        _run_gate(
            monkeypatch,
            tmp_path,
            override={
                "trading_pnl": Decimal("15"),  # realized 10 + carry 5
                "carry_pnl": Decimal("5"),
                "total_pnl": Decimal("20"),
            },
        )
    assert "promotion PnL is not trading-only" in str(exc_info.value)
