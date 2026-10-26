"""Strict read-only projection of the broker-activity accounting ledger.

The dashboard never calls Alpaca. This module opens the Phase 1
``AccountingLedger`` through ``open_readonly`` and projects only its concrete
published contract:

* ``positions()`` -> qty, avg_price, cost_basis, acquisition timestamps
* ``balances()`` -> cash, opening_cash, realized_pnl, fees_paid, equity_basis,
  unreconciled_count
* ``latest_snapshot()`` -> persisted broker reconciliation evidence
* ``summary()`` -> immutable account scope

``equity_basis`` is book cost basis, not current equity. The ledger has no
market marks, so the dashboard reports current equity as unavailable instead
of presenting cost basis as account value. Performance metrics require marked
cash-flow-adjusted equity; ledger snapshots without those fields are
unavailable rather than annualized.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

DEFAULT_LEDGER_PATH = "models/account_ledger.db"
LEDGER_PATH_ENV = "FINANCEBOT_ACCOUNT_LEDGER_PATH"

POSITION_COLUMNS = ["symbol", "quantity", "average_entry_price", "cost_basis"]
EQUITY_COLUMNS = ["timestamp", "equity", "cash_flow"]


@dataclass(frozen=True)
class AccountSnapshot:
    """Read-only ledger state plus the latest persisted reconciliation report."""

    path: str
    available: bool
    reason: str = ""
    scope_mode: str | None = None
    account_id: str | None = None
    snapshot_at: datetime | None = None
    snapshot_age_seconds: float | None = None
    cash: float | None = None
    equity: float | None = None
    realized_pnl: float | None = None
    fees_paid: float | None = None
    book_cost_basis: float | None = None
    unreconciled_count: int | None = None
    reconciliation_ok: bool | None = None
    reconciliation_issues: tuple[str, ...] = ()
    positions: pd.DataFrame = field(
        default_factory=lambda: pd.DataFrame(columns=POSITION_COLUMNS)
    )
    equity_history: pd.DataFrame = field(
        default_factory=lambda: pd.DataFrame(columns=EQUITY_COLUMNS)
    )


@dataclass(frozen=True)
class PerformanceResult:
    """Validated equity metrics or an explicit reason they are unavailable."""

    available: bool
    reason: str = ""
    observations: int | None = None
    periods_per_year: float | None = None
    total_return: float | None = None
    max_drawdown: float | None = None
    sharpe: float | None = None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal) and not value.is_finite():
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if np.isfinite(result) else None


def _timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        result = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if pd.isna(result):
        return None
    result = result.tz_localize("UTC") if result.tzinfo is None else result.tz_convert("UTC")
    return result.to_pydatetime()


def _scope_fields(summary: dict[str, Any]) -> tuple[str | None, str | None]:
    scope = summary.get("scope")
    if not isinstance(scope, dict):
        raise TypeError("AccountingLedger.summary().scope must be a dict")
    mode = scope.get("mode")
    account_id = scope.get("account_id")
    if mode not in {"paper", "live"} or not isinstance(account_id, str) or not account_id:
        raise ValueError("ledger scope must contain mode in {paper, live} and account_id")
    return mode, account_id


def _project_positions(raw_positions: Any) -> pd.DataFrame:
    """Project exact positions() fields; do not accept or invent market marks."""
    if not isinstance(raw_positions, dict):
        raise TypeError("AccountingLedger.positions() must return a dict")
    if not raw_positions:
        return pd.DataFrame(columns=POSITION_COLUMNS)

    rows: list[dict[str, Any]] = []
    for symbol, raw in raw_positions.items():
        if not isinstance(symbol, str) or not isinstance(raw, dict):
            raise TypeError("AccountingLedger.positions() entries must be dicts")
        required = {"qty", "avg_price", "cost_basis"}
        missing = required - set(raw)
        if missing:
            raise ValueError(f"position {symbol!r} missing fields: {sorted(missing)}")
        rows.append(
            {
                "symbol": symbol,
                "quantity": _number(raw["qty"]),
                "average_entry_price": _number(raw["avg_price"]),
                "cost_basis": _number(raw["cost_basis"]),
            }
        )
    return pd.DataFrame(rows, columns=POSITION_COLUMNS)


def _project_snapshot(snapshot: Any) -> tuple[datetime | None, bool | None, tuple[str, ...]]:
    """Read reconciliation only from the persisted latest snapshot contract."""
    if snapshot is None:
        return None, None, ()
    if not isinstance(snapshot, dict):
        raise TypeError("AccountingLedger.latest_snapshot() must return a dict or None")

    captured_at = _timestamp(snapshot.get("snapshot_at"))
    reconciliation = snapshot.get("reconciliation")
    if not isinstance(reconciliation, dict):
        raise ValueError("latest snapshot has no reconciliation report")
    ok = reconciliation.get("ok")
    if not isinstance(ok, bool):
        raise TypeError("latest snapshot reconciliation.ok must be a bool")
    issues = reconciliation.get("issues") or ()
    if isinstance(issues, str):
        issues = (issues,)
    return captured_at, ok, tuple(str(issue) for issue in issues)


def _project_marked_history(history: Any) -> pd.DataFrame:
    """Accept only marked equity with explicit cash flows; ignore cost basis."""
    if not isinstance(history, list) or not history:
        return pd.DataFrame(columns=EQUITY_COLUMNS)
    frame = pd.DataFrame(history)
    if not set(EQUITY_COLUMNS).issubset(frame.columns):
        return pd.DataFrame(columns=EQUITY_COLUMNS)

    frame = frame[EQUITY_COLUMNS].copy()
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], errors="coerce", utc=True)
    for column in ("equity", "cash_flow"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if frame.isna().any(axis=None):
        raise ValueError("marked equity history contains invalid observations")
    return frame.sort_values("timestamp").reset_index(drop=True)


def _load_ledger(path: str) -> Any:
    from src.accounting import AccountingLedger

    return AccountingLedger.open_readonly(path)


def resolve_ledger_path(path: str | None = None) -> str:
    """Resolve one ledger file without guessing between multiple accounts."""
    configured = path or os.environ.get(LEDGER_PATH_ENV, "").strip()
    if configured:
        return configured
    default = Path(DEFAULT_LEDGER_PATH)
    if default.exists():
        return str(default)

    candidates = sorted(default.parent.glob(f"{default.stem}.*{default.suffix}"))
    if len(candidates) == 1:
        return str(candidates[0])
    return str(default)


def load_account_snapshot(
    path: str | None = None,
    *,
    now: datetime | None = None,
) -> AccountSnapshot:
    """Open the concrete ledger read-only and project its stable read API."""
    ledger_path = resolve_ledger_path(path)
    if not Path(ledger_path).exists():
        return AccountSnapshot(path=ledger_path, available=False, reason="account ledger not found")

    ledger: Any = None
    try:
        ledger = _load_ledger(ledger_path)
        positions = _project_positions(ledger.positions())

        balances = ledger.balances()
        if not isinstance(balances, dict):
            raise TypeError("AccountingLedger.balances() must return a dict")
        cash = _number(balances.get("cash"))
        if cash is None:
            raise ValueError("AccountingLedger.balances() cash must be numeric")
        unreconciled_count = balances.get("unreconciled_count")
        if isinstance(unreconciled_count, bool) or not isinstance(unreconciled_count, int):
            raise ValueError("AccountingLedger.balances().unreconciled_count must be an int")

        scope_mode, account_id = _scope_fields(ledger.summary())
        snapshot_at, reconciliation_ok, reconciliation_issues = _project_snapshot(
            ledger.latest_snapshot()
        )
        age_seconds = None
        if snapshot_at is not None:
            reference = now or datetime.now(timezone.utc)
            if reference.tzinfo is None:
                reference = reference.replace(tzinfo=timezone.utc)
            age_seconds = max(0.0, (reference - snapshot_at).total_seconds())

        return AccountSnapshot(
            path=ledger_path,
            available=True,
            scope_mode=scope_mode,
            account_id=account_id,
            snapshot_at=snapshot_at,
            snapshot_age_seconds=age_seconds,
            cash=cash,
            equity=None,
            realized_pnl=_number(balances.get("realized_pnl")),
            fees_paid=_number(balances.get("fees_paid")),
            book_cost_basis=_number(balances.get("equity_basis")),
            unreconciled_count=unreconciled_count,
            reconciliation_ok=reconciliation_ok,
            reconciliation_issues=reconciliation_issues,
            positions=positions,
            equity_history=_project_marked_history(ledger.equity_history()),
        )
    except Exception as exc:  # noqa: BLE001 -- unavailable is safer than fabricated state
        return AccountSnapshot(path=ledger_path, available=False, reason=str(exc))
    finally:
        close = getattr(ledger, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 -- best-effort read-only close
                pass


def _annualization_periods(history: pd.DataFrame) -> float | None:
    if len(history) < 3:
        return None
    timestamps = pd.to_datetime(history["timestamp"], utc=True).sort_values()
    if timestamps.duplicated().any():
        return None
    deltas = timestamps.diff().dropna().dt.total_seconds()
    cadence = float(deltas.median())
    if cadence <= 0 or not bool((deltas == cadence).all()):
        return None
    return 365.25 * 24.0 * 60.0 * 60.0 / cadence


def verified_performance(snapshot: AccountSnapshot) -> PerformanceResult:
    """Use only validated_equity_metrics for fixed-cadence marked observations."""
    if not snapshot.available:
        return PerformanceResult(False, snapshot.reason or "account ledger unavailable")
    if snapshot.reconciliation_ok is not True:
        return PerformanceResult(False, "broker reconciliation is not verified clean")
    if snapshot.equity_history.empty:
        return PerformanceResult(
            False,
            "no marked, cash-flow-adjusted equity history is stored in the ledger",
        )

    periods_per_year = _annualization_periods(snapshot.equity_history)
    if periods_per_year is None:
        return PerformanceResult(False, "equity observation cadence is irregular or unverified")

    try:
        from src.analytics import validated_equity_metrics
    except ImportError:
        return PerformanceResult(False, "shared validated_equity_metrics API is unavailable")

    try:
        metrics = validated_equity_metrics(
            snapshot.equity_history["equity"],
            periods_per_year=periods_per_year,
            cash_flows=snapshot.equity_history["cash_flow"],
        )
    except ValueError as exc:
        return PerformanceResult(False, f"shared metrics rejected observations: {exc}")
    if metrics is None:
        return PerformanceResult(False, "shared metrics returned undefined")
    values = {
        "sharpe": _number(getattr(metrics, "sharpe", None)),
        "total_return": _number(getattr(metrics, "total_return", None)),
        "max_drawdown": _number(getattr(metrics, "max_drawdown", None)),
    }
    if any(value is None for value in values.values()):
        return PerformanceResult(False, "shared metrics returned undefined")
    return PerformanceResult(
        True,
        observations=len(snapshot.equity_history),
        periods_per_year=round(periods_per_year, 6),
        total_return=values["total_return"],
        max_drawdown=values["max_drawdown"],
        sharpe=values["sharpe"],
    )


def account_label(snapshot: AccountSnapshot) -> str:
    if snapshot.scope_mode is None:
        return "unavailable"
    return f"{snapshot.scope_mode} ({snapshot.account_id})" if snapshot.account_id else snapshot.scope_mode


def age_label(seconds: float | None) -> str:
    if seconds is None:
        return "unavailable"
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.1f}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def format_money(value: float | None) -> str:
    return "unavailable" if value is None else f"${value:,.2f}"


def format_ratio(value: float | None, *, percent: bool = False) -> str:
    if value is None:
        return "unavailable"
    return f"{value * 100:.2f}%" if percent else f"{value:.4f}"
