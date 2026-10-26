#!/usr/bin/env python3
"""Read-only Alpaca account backfill and reconciliation report CLI."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from src.account_sync import AccountActivitySync, AccountSyncError, namespaced_db_path
from src.accounting import (
    AccountScope,
    AccountingError,
    AccountingLedger,
    AccountingMetadataError,
    _parse_timestamp,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="SQLite accounting database path")
    parser.add_argument("--since", help="ISO-8601 timezone-aware activity start")
    parser.add_argument("--opening-cash", type=Decimal, help="explicit opening cash balance")
    parser.add_argument(
        "--confirm-empty-start",
        action="store_true",
        help="confirm that opening inventory is empty (required for first bootstrap)",
    )
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument(
        "--paper",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="use the Alpaca paper endpoint (default: true)",
    )
    parser.add_argument("--strategy-fingerprint")
    parser.add_argument("--config-fingerprint")
    parser.add_argument("--json", action="store_true", help="emit JSON report")
    parser.add_argument("--snapshot", action="store_true", help="persist a reconciliation snapshot")
    return parser


def _db_path(base: str, scope: AccountScope) -> str:
    return namespaced_db_path(base, scope)


def _open_or_bootstrap(
    *,
    base_path: str,
    scope: AccountScope,
    opening_cash: Decimal | None,
    start_at: datetime | None,
    confirm_empty_start: bool,
    strategy_fingerprint: str | None,
    config_fingerprint: str | None,
) -> AccountingLedger:
    path = _db_path(base_path, scope)
    if Path(path).exists():
        return AccountingLedger.open_existing(path)
    if opening_cash is None or start_at is None or not confirm_empty_start:
        raise AccountingMetadataError(
            "new ledger requires --opening-cash, --since, and --confirm-empty-start."
        )
    return AccountingLedger(
        path,
        scope,
        opening_cash,
        start_at,
        empty_start_confirmed=True,
        strategy_fingerprint=strategy_fingerprint,
        config_fingerprint=config_fingerprint,
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for secret in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        if not os.environ.get(secret):
            print(
                f"error: missing environment variable {secret}; no secret value is logged.",
                file=sys.stderr,
            )
            return 2
    try:
        start_at = None
        if args.since:
            start_at, date_only = _parse_timestamp(args.since, "--since")
            if date_only:
                raise AccountingError("--since must include a timezone offset.")

        # Identity is resolved read-only before the account-scoped DB path is
        # chosen, so a client can never write paper facts into a live ledger.
        sync = AccountActivitySync.from_env(paper=args.paper, min_delay_seconds=args.delay)
        scope = sync.resolve_scope_without_ledger()
        ledger = _open_or_bootstrap(
            base_path=args.db,
            scope=scope,
            opening_cash=args.opening_cash,
            start_at=start_at,
            confirm_empty_start=args.confirm_empty_start,
            strategy_fingerprint=args.strategy_fingerprint,
            config_fingerprint=args.config_fingerprint,
        )
        sync.attach_ledger(ledger)

        result = sync.full_refresh(since=start_at, page_size=args.page_size)
        report = sync.sync_reconciliation()
        if args.snapshot:
            ledger.snapshot(
                broker_cash=None,
                broker_positions=None,
                note="audit_account full refresh",
            )
        ledger_report = ledger.report()
        output = {
            "sync": result.to_dict(),
            "reconciliation": report.to_dict(),
            "account": ledger_report,
        }
        if args.json:
            print(json.dumps(output, indent=2, sort_keys=True, default=str))
        else:
            _print_human(output)
        return 0 if result.complete and report.ok else 1
    except (AccountingError, AccountSyncError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _has_namespace_placeholder(path: str) -> bool:
    return any(token in path for token in ("{mode}", "{account}", "{scope}"))


def _print_human(output: dict) -> None:
    sync = output["sync"]
    recon = output["reconciliation"]
    account = output["account"]
    print(
        "account: mode={scope_mode} paper={paper} id={account_id}".format(
            **account["scope"]
        )
    )
    print(
        "sync: pages={pages} activities={activities} inserted={inserted} "
        "duplicates={duplicates} unreconciled={unreconciled}".format(**sync)
    )
    balances = account["balances"]
    print(
        "ledger: cash={cash} equity_basis={equity_basis} realized_pnl={realized_pnl} "
        "unreconciled={unreconciled_count}".format(**balances)
    )
    print(
        "reconcile: ok={ok} cash_ok={cash_ok} positions_ok={positions_ok} "
        "cash_delta={cash_delta} issues={issues}".format(**recon)
    )
    for item in recon["unreconciled_activities"]:
        print(
            "UNRECONCILED {activity_type} {activity_id}: {reasons}".format(
                **item
            )
        )
    for symbol, row in recon.get("position_deltas", {}).items():
        print(
            "position {symbol}: broker={broker_qty} ledger={ledger_qty} "
            "delta={delta} ok={ok}".format(symbol=symbol, **row)
        )


if __name__ == "__main__":
    raise SystemExit(main())
