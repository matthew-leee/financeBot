"""Read-only Alpaca account-activity sync for :mod:`src.accounting`.

Only official ``alpaca-py`` read calls are used here.  The SDK's current
``TradingClient`` does not expose a typed activities helper, so this module uses
``TradingClient.get`` against the documented read-only account-activities
endpoint.  It never submits, cancels, replaces, or otherwise mutates broker
orders.
"""

from __future__ import annotations

import csv
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import config
from src.accounting import (
    AccountScope,
    AccountingLedger,
    AccountingValidationError,
    ReconciliationReport,
    _datetime_text,
    _parse_timestamp,
    canonical_symbol,
)


class AccountSyncError(RuntimeError):
    """A read-only broker sync operation failed safely."""


# How far a broker FILL may sit from its order-acknowledgement row when the two
# can only be matched on ticker + side + time (no broker/client order id).
# Market orders fill within seconds; an hour is already generous, and a wider
# window would risk attaching the WRONG arrival price (which would mask real
# slippage instead of measuring it).
ACK_REFERENCE_MATCH_WINDOW_SECONDS = 3600.0

# ACK statuses that mean the order never executed (so it has no arrival fill).
_ACK_NON_FILL_STATUSES = frozenset(
    {"rejected", "canceled", "cancelled", "expired", "replaced", "done_for_day"}
)

# Optional broker-side id fields on an activity, in match-priority order.
_ACTIVITY_BROKER_ORDER_KEYS = ("broker_order_id", "order_id")
_ACTIVITY_CLIENT_ORDER_KEYS = ("client_order_id", "client_orderid")
_FILL_ACTIVITY_TYPES = frozenset({"FILL", "FILL_FEE"})


@dataclass(frozen=True)
class SyncResult:
    scope: AccountScope
    pages: int
    activities: int
    inserted: int
    duplicates: int
    unreconciled: int
    complete: bool
    since: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_mode": self.scope.mode,
            "paper": self.scope.paper,
            "account_id": self.scope.account_id,
            "pages": self.pages,
            "activities": self.activities,
            "inserted": self.inserted,
            "duplicates": self.duplicates,
            "unreconciled": self.unreconciled,
            "complete": self.complete,
            "since": _datetime_text(self.since) if self.since else None,
        }


def namespaced_db_path(path: str, scope: AccountScope) -> str:
    """Return a collision-free DB path bound to one immutable account scope.

    ``{mode}``, ``{account}``, and ``{scope}`` placeholders are expanded when
    present.  Otherwise the scope is inserted before the suffix, so the same
    base path can safely serve paper and live accounts side by side.
    """
    account = re.sub(r"[^A-Za-z0-9_.-]+", "_", scope.account_id)
    values = {"mode": scope.mode, "account": account, "scope": f"{scope.mode}-{account}"}
    if any(token in path for token in ("{mode}", "{account}", "{scope}")):
        return path.format(**values)
    if "/" in path or "\\" in path:
        head, _, tail = path.replace("\\", "/").rpartition("/")
        prefix = f"{head}/" if head else ""
    else:
        prefix = ""
        tail = path
    if "." in tail:
        stem, _, suffix = tail.rpartition(".")
        filename = f"{stem}.{values['scope']}.{suffix}"
    else:
        filename = f"{tail}.{values['scope']}"
    return prefix + filename


def discover_scoped_ledger_path(
    base: str,
    *,
    paper: bool,
    account_id: str | None = None,
) -> str | None:
    """Resolve the account-scoped ledger path for ``base`` (fail closed).

    With a non-empty ``account_id`` this is exactly
    :func:`namespaced_db_path` for that scope. Without one, the ``base``
    parent directory is scanned for existing ``{stem}.{mode}-*.{suffix}``
    files strictly scoped to ``mode``; exactly one match is returned, zero
    or multiple distinct matches return ``None`` (never guess between two
    accounts, never cross-mix paper and live).
    """
    mode = "paper" if paper else "live"
    if account_id is not None and str(account_id).strip() != "":
        return namespaced_db_path(
            base, AccountScope(mode=mode, account_id=str(account_id))
        )
    base_path = Path(str(base))
    parent = base_path.parent
    try:
        entries = list(parent.iterdir())
    except OSError:
        return None
    tail = base_path.name
    if "." in tail:
        stem, _, suffix = tail.rpartition(".")
    else:
        stem, suffix = tail, ""
    prefix = f"{stem}.{mode}-"
    suffix_part = f".{suffix}" if suffix else ""
    matches: list[str] = []
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        name = entry.name
        if not name.startswith(prefix):
            continue
        if suffix_part and not name.endswith(suffix_part):
            continue
        middle = name[len(prefix) : len(name) - len(suffix_part) if suffix_part else len(name)]
        if not middle:
            continue
        matches.append(str(entry))
    distinct = sorted(set(matches))
    if len(distinct) == 1:
        return distinct[0]
    return None


@dataclass(frozen=True)
class AckReference:
    """One order-arrival reference price recorded in ``order_acks_log.csv``."""

    reference_price: Decimal
    ticker: str
    side: str
    at: datetime | None
    client_order_id: str = ""
    broker_order_id: str = ""
    size: Decimal | None = None


def _positive_decimal(value: Any) -> Decimal | None:
    """Parse a positive finite Decimal, or ``None`` (never raise on feed junk)."""
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed <= Decimal("0"):
        return None
    return parsed


def _optional_timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed, date_only = _parse_timestamp(value, "timestamp")
    except AccountingValidationError:
        return None
    return None if date_only else parsed


def load_ack_references(path: str | None = None) -> list[AckReference]:
    """Read arrival reference prices from the order-ACK CSV (read-only).

    The CSV is written by ``src.trade_log.append_order_ack`` at order arrival and
    is the ONLY record of the price the decision was made against. It is never a
    fill/PnL source: this function only recovers the reference price so the
    accounting ledger can measure arrival slippage (SPEC-W1-11). A missing file
    is normal (no orders yet); malformed rows are skipped, never guessed.
    """
    target = path or config.ORDER_ACK_LOG_PATH
    if not target or not os.path.exists(target):
        return []
    references: list[AckReference] = []
    try:
        with open(target, "r", newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if not isinstance(row, Mapping):
                    continue
                status = str(row.get("status") or "").strip().lower()
                if status in _ACK_NON_FILL_STATUSES:
                    continue
                reference_price = _positive_decimal(row.get("reference_price"))
                if reference_price is None:
                    continue
                ticker = canonical_symbol(row.get("ticker"))
                side = str(row.get("side") or "").strip().lower()
                if not ticker or side not in {"buy", "sell"}:
                    continue
                references.append(
                    AckReference(
                        reference_price=reference_price,
                        ticker=ticker,
                        side=side,
                        at=_optional_timestamp(row.get("timestamp")),
                        client_order_id=str(row.get("client_order_id") or "").strip(),
                        broker_order_id=str(row.get("broker_order_id") or "").strip(),
                        size=_positive_decimal(row.get("size")),
                    )
                )
    except OSError as exc:
        raise AccountSyncError(
            f"order-acknowledgement log at {target} is unreadable: {exc}. The "
            f"arrival reference prices it carries cannot be recovered."
        ) from exc
    except csv.Error as exc:
        raise AccountSyncError(
            f"order-acknowledgement log at {target} is not valid CSV: {exc}"
        ) from exc
    return references


class AckReferenceIndex:
    """Match a broker FILL to the arrival reference price it executed against.

    Three matches are attempted, most reliable first:

    1. ``broker_order_id`` (an ACK row and a FILL activity sharing the broker id);
    2. ``client_order_id`` (our own idempotency key);
    3. ticker + side + timestamp proximity, within
       :data:`ACK_REFERENCE_MATCH_WINDOW_SECONDS` and (when both are known)
       only if the acknowledged size can cover the filled quantity.

    No match means no reference: the fill stays explicitly unverified instead of
    silently acquiring a fabricated 0bps slippage.
    """

    def __init__(self, references: Iterable[AckReference] = ()) -> None:
        self._references = tuple(references)
        self._by_broker_id: dict[str, AckReference] = {}
        self._by_client_id: dict[str, AckReference] = {}
        self._by_symbol_side: dict[tuple[str, str], list[AckReference]] = {}
        for reference in self._references:
            if reference.broker_order_id:
                self._by_broker_id.setdefault(reference.broker_order_id, reference)
            if reference.client_order_id:
                self._by_client_id.setdefault(reference.client_order_id, reference)
            self._by_symbol_side.setdefault(
                (reference.ticker, reference.side), []
            ).append(reference)

    @classmethod
    def from_csv(cls, path: str | None = None) -> "AckReferenceIndex":
        return cls(load_ack_references(path))

    def __len__(self) -> int:
        return len(self._references)

    def lookup(self, activity: Mapping[str, Any]) -> tuple[Decimal, str] | None:
        """Return ``(reference_price, match_kind)`` for a FILL activity."""
        if not self._references or not isinstance(activity, Mapping):
            return None
        activity_type = str(
            _value(activity, "activity_type", "type", "activityType") or ""
        ).strip().upper()
        if activity_type != "FILL":
            return None

        for key in _ACTIVITY_BROKER_ORDER_KEYS:
            candidate = str(_value(activity, key) or "").strip()
            if candidate and candidate in self._by_broker_id:
                match = self._by_broker_id[candidate]
                return match.reference_price, "broker_order_id"
        for key in _ACTIVITY_CLIENT_ORDER_KEYS:
            candidate = str(_value(activity, key) or "").strip()
            if candidate and candidate in self._by_client_id:
                match = self._by_client_id[candidate]
                return match.reference_price, "client_order_id"

        ticker = canonical_symbol(_value(activity, "symbol", "asset_symbol"))
        side = str(_value(activity, "side", "order_side") or "").strip().lower()
        occurred_at = _optional_timestamp(
            _value(
                activity,
                "transaction_time",
                "date",
                "timestamp",
                "created_at",
                "time",
            )
        )
        if not ticker or side not in {"buy", "sell"} or occurred_at is None:
            return None
        filled_qty = _positive_decimal(_value(activity, "qty", "quantity", "filled_qty"))
        best: tuple[float, AckReference] | None = None
        for reference in self._by_symbol_side.get((ticker, side), ()):  # type: ignore[arg-type]
            if reference.at is None:
                continue
            delta = abs((occurred_at - reference.at).total_seconds())
            if delta > ACK_REFERENCE_MATCH_WINDOW_SECONDS:
                continue
            if (
                filled_qty is not None
                and reference.size is not None
                and reference.size < filled_qty
            ):
                # An acknowledgement for fewer shares cannot be the arrival
                # reference for a larger fill.
                continue
            if best is None or delta < best[0]:
                best = (delta, reference)
        if best is None:
            return None
        return best[1].reference_price, "ticker_side_time"


class AccountActivitySync:
    """Throttled, paginated, read-only activity importer."""

    def __init__(
        self,
        *,
        client: Any,
        paper: bool,
        ledger: AccountingLedger | None = None,
        min_delay_seconds: float = 1.0,
        max_pages: int = 1000,
        max_activities: int = 100_000,
        order_ack_path: str | None = None,
        attach_references: bool = True,
    ) -> None:
        if min_delay_seconds < 0.0:
            raise ValueError("min_delay_seconds must be non-negative.")
        if max_pages <= 0 or max_activities <= 0:
            raise ValueError("max_pages and max_activities must be positive.")
        self._client = client
        self.paper = bool(paper)
        self.ledger = ledger
        self.min_delay_seconds = float(min_delay_seconds)
        self.max_pages = int(max_pages)
        self.max_activities = int(max_activities)
        # Arrival reference prices (SPEC-W1-11). Resolved lazily so tests/config
        # overrides applied after construction are still honoured.
        self.order_ack_path = order_ack_path
        self.attach_references = bool(attach_references)
        self._reference_index: AckReferenceIndex | None = None
        self._references_unavailable = False
        self._last_call = 0.0
        if ledger is not None and ledger.scope.paper != self.paper:
            raise AccountSyncError("injected paper/live binding does not match ledger account scope.")

    @classmethod
    def from_env(
        cls,
        *,
        paper: bool = True,
        ledger: AccountingLedger | None = None,
        min_delay_seconds: float = 1.0,
    ) -> "AccountActivitySync":
        """Build an SDK client from the required Alpaca environment variables."""
        try:
            key = os.environ["APCA_API_KEY_ID"]
            secret = os.environ["APCA_API_SECRET_KEY"]
        except KeyError as exc:
            raise AccountSyncError(
                f"missing environment variable {exc.args[0]}; set APCA_API_KEY_ID and "
                "APCA_API_SECRET_KEY."
            ) from exc
        from alpaca.trading.client import TradingClient

        client = TradingClient(key, secret, paper=paper)
        return cls(
            client=client,
            paper=paper,
            ledger=ledger,
            min_delay_seconds=min_delay_seconds,
        )

    # -- read-only plumbing -------------------------------------------------

    def _call(self, label: str, function: Callable[[], Any]) -> Any:
        elapsed = time.monotonic() - self._last_call
        wait = self.min_delay_seconds - elapsed
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()
        try:
            return function()
        except Exception as exc:  # noqa: BLE001 -- all transport failures fail closed
            raise AccountSyncError(f"Alpaca read call failed: {label}.") from exc

    def resolve_scope(self) -> AccountScope:
        """Read account identity and bind it to this sync's paper/live mode."""
        account = self._call("get_account", self._client.get_account)
        account_id = _value(account, "id", "account_id", "account_number")
        if account_id is None or str(account_id).strip() == "":
            raise AccountSyncError("Alpaca account payload has no account id.")
        scope = AccountScope(mode="paper" if self.paper else "live", account_id=str(account_id))
        self.verify_ledger(scope)
        return scope

    def verify_ledger(self, scope: AccountScope | None = None) -> AccountScope:
        """Verify that this client's identity matches the ledger's immutable scope."""
        if self.ledger is None:
            if scope is None:
                raise AccountSyncError("ledger is not attached and no account scope was supplied.")
            return scope
        resolved = scope or self.resolve_scope_without_ledger()
        if resolved.key != self.ledger.scope.key:
            raise AccountSyncError(
                f"account scope mismatch: ledger is {self.ledger.scope.key!r}, "
                f"broker client resolved {resolved.key!r}."
            )
        return resolved

    def attach_ledger(self, ledger: AccountingLedger) -> None:
        """Bind this read-only client session to a ledger after scope discovery."""
        if ledger.scope.paper != self.paper:
            raise AccountSyncError("injected paper/live binding does not match ledger account scope.")
        self.ledger = ledger
        self.verify_ledger(ledger.scope)

    def resolve_scope_without_ledger(self) -> AccountScope:
        account = self._call("get_account", self._client.get_account)
        account_id = _value(account, "id", "account_id", "account_number")
        if account_id is None or str(account_id).strip() == "":
            raise AccountSyncError("Alpaca account payload has no account id.")
        return AccountScope(mode="paper" if self.paper else "live", account_id=str(account_id))

    # -- activity pagination ------------------------------------------------

    @staticmethod
    def _extract_page(payload: Any) -> tuple[list[Mapping[str, Any]], str | None]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, Mapping)], None
        if isinstance(payload, Mapping):
            raw = payload.get("activities", payload.get("items", []))
            token = payload.get("next_page_token") or payload.get("next_page")
            if raw is None:
                raw = []
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
                raise AccountSyncError("Alpaca activities response has a non-list payload.")
            return [item for item in raw if isinstance(item, Mapping)], str(token) if token else None
        raise AccountSyncError("Alpaca activities response has an unsupported shape.")

    def _pages(self, *, since: datetime | None, page_size: int):
        base_params: dict[str, Any] = {"page_size": int(page_size), "direction": "asc"}
        if since is not None:
            base_params["after"] = _datetime_text(since)
        page_token: str | None = None
        seen_tokens: set[str] = set()
        seen_signatures: set[tuple[str, ...]] = set()
        pages = 0
        total = 0
        while True:
            params = dict(base_params)
            if page_token is not None:
                params["page_token"] = page_token
            payload = self._call(
                "account_activities",
                lambda params=params: self._client.get("/account/activities", data=params),
            )
            activities, supplied_token = self._extract_page(payload)
            if activities:
                ids = tuple(
                    str(_value(item, "id", "activity_id") or "") for item in activities
                )
                if any(not activity_id for activity_id in ids):
                    raise AccountSyncError("Alpaca activities page contains an activity without id.")
                signature = ids
                if signature in seen_signatures:
                    raise AccountSyncError("Alpaca activities pagination repeated a page.")
                seen_signatures.add(signature)
                pages += 1
                total += len(activities)
                if pages > self.max_pages:
                    raise AccountSyncError("Alpaca activities pagination exceeded max_pages.")
                if total > self.max_activities:
                    raise AccountSyncError("Alpaca activities pagination exceeded max_activities.")
                yield activities
            elif page_token is not None:
                # An empty page ends a raw-list traversal.
                return

            if len(activities) < int(page_size) and supplied_token is None:
                return
            next_token = supplied_token or (
                str(_value(activities[-1], "id", "activity_id")) if activities else None
            )
            if not next_token:
                return
            if next_token in seen_tokens or next_token == page_token:
                raise AccountSyncError("Alpaca activities pagination repeated a page token.")
            seen_tokens.add(next_token)
            page_token = next_token

    def full_refresh(
        self,
        *,
        since: datetime | str | None = None,
        page_size: int = 100,
    ) -> SyncResult:
        """Read all activity pages and ingest them idempotently into the ledger."""
        if self.ledger is None:
            raise AccountSyncError("full_refresh requires an attached ledger.")
        if page_size <= 0:
            raise AccountSyncError("page_size must be positive.")
        since_dt: datetime | None
        if since is None:
            since_dt = None
        else:
            since_dt, date_only = _parse_timestamp(since, "since")
            if date_only:
                raise AccountingValidationError("since must be timezone-aware.")

        scope = self.verify_ledger()
        inserted = duplicates = unreconciled = activities_count = pages = 0
        for page in self._pages(since=since_dt, page_size=page_size):
            result = self.ledger.ingest_activities(page)
            inserted += result.inserted
            duplicates += result.duplicates
            # AFTER ingestion, so every matched activity exists in the ledger and
            # the reference lands in the dedicated table (never in the payload).
            self._record_arrival_references(page)
            unreconciled = result.unreconciled
            activities_count += len(page)
            pages += 1
        return SyncResult(
            scope=scope,
            pages=pages,
            activities=activities_count,
            inserted=inserted,
            duplicates=duplicates,
            unreconciled=unreconciled,
            complete=True,
            since=since_dt,
        )

    def sync_once(
        self,
        *,
        since: datetime | str | None = None,
        page_size: int = 100,
        lookback_seconds: float = 300.0,
    ) -> SyncResult:
        """Incremental read-only sync cursor (SPEC-W7-07c T2.2).

        Fails closed without an attached ledger. The ACK reference cache is
        cleared on every call so newly written ``order_acks_log.csv`` rows
        are matched on this cycle. When ``since`` is not supplied the cursor
        is the ledger's latest activity timestamp minus a five-minute
        overlap (idempotent ``activity_id`` ingestion deduplicates it); an
        empty ledger performs an initial full backfill.
        """
        if self.ledger is None:
            raise AccountSyncError("sync_once requires an attached ledger.")
        self._reference_index = None
        self._references_unavailable = False
        effective_since: datetime | str | None = since
        if since is None:
            latest = self.ledger.latest_activity_timestamp()
            if latest is not None:
                effective_since = latest - timedelta(
                    seconds=max(0.0, float(lookback_seconds))
                )
            else:
                effective_since = None
        return self.full_refresh(since=effective_since, page_size=page_size)

    # -- arrival reference prices (SPEC-W1-11) -----------------------------

    def reference_index(self) -> AckReferenceIndex:
        """Order-arrival reference prices from the ACK CSV (cached per sync)."""
        if self._reference_index is None:
            self._reference_index = AckReferenceIndex.from_csv(self.order_ack_path)
        return self._reference_index

    def _record_arrival_references(self, page: Sequence[Mapping[str, Any]]) -> int:
        """Record order-arrival reference prices for the fills in ``page``.

        Broker activities do not carry the price our decision was made against,
        so the promotion gate's slippage evidence is only verifiable if the ACK
        row is matched back onto the fill. The matched value is written to the
        ledger's dedicated ``fill_references`` table (never into the immutable
        broker payload, whose hash must stay stable across idempotent re-syncs),
        and it can therefore also be backfilled onto fills ingested before this
        capture existed.
        """
        if not self.attach_references or self._references_unavailable:
            return 0
        if self.ledger is None:
            return 0
        try:
            index = self.reference_index()
        except AccountSyncError:
            # Fail visible, not fatal: the affected fills stay explicitly
            # unverified and the promotion gate refuses to pass on them.
            print(
                "[account_sync] WARNING: order-acknowledgement log is unavailable; "
                "fill arrival reference prices cannot be recorded."
            )
            self._references_unavailable = True
            return 0
        if not len(index):
            self._references_unavailable = True
            return 0

        matches: dict[str, dict[str, Any]] = {}
        for activity in page:
            activity_id = str(_value(activity, "id", "activity_id") or "")
            if not activity_id or _has_reference_price(activity):
                continue
            match = index.lookup(activity)
            if match is None:
                continue
            reference_price, match_kind = match
            matches[activity_id] = {
                "reference_price": reference_price,
                "source": "order_acks_log",
                "match_kind": match_kind,
            }
        if not matches:
            return 0
        try:
            return self.ledger.set_fill_references(matches)
        except AccountingValidationError as exc:
            # An activity that is not (yet) in the ledger cannot carry evidence.
            print(f"[account_sync] WARNING: reference prices not recorded: {exc}")
            return 0

    # -- read-only truth snapshot ------------------------------------------

    def account_cash(self) -> Decimal:
        account = self._call("get_account", self._client.get_account)
        value = _value(account, "cash")
        if value is None:
            raise AccountSyncError("Alpaca account payload has no cash balance.")
        try:
            cash = Decimal(str(value))
        except Exception as exc:  # noqa: BLE001
            raise AccountSyncError("Alpaca cash balance is not decimal.") from exc
        if not cash.is_finite():
            raise AccountSyncError("Alpaca cash balance is not finite.")
        return cash

    def positions(self) -> list[dict[str, Any]]:
        raw = self._call("get_all_positions", self._client.get_all_positions)
        if raw is None:
            raise AccountSyncError("Alpaca positions payload is missing.")
        output: list[dict[str, Any]] = []
        for item in raw:
            symbol = _value(item, "symbol", "asset_symbol")
            qty = _value(item, "qty")
            if symbol is None or qty is None:
                raise AccountSyncError("Alpaca position payload is missing symbol or qty.")
            output.append({"symbol": canonical_symbol(symbol), "qty": str(qty)})
        return output

    def sync_reconciliation(self) -> ReconciliationReport:
        """Fetch account cash/positions read-only and reconcile against the ledger."""
        if self.ledger is None:
            raise AccountSyncError("sync_reconciliation requires an attached ledger.")
        self.verify_ledger()
        cash = self.account_cash()
        positions = self.positions()
        return self.ledger.reconcile(cash, positions)

    def account_summary(self) -> dict[str, Any]:
        """Read-only account summary for CLI/report output."""
        account = self._call("get_account", self._client.get_account)
        scope = self.resolve_scope()
        return {
            "scope_mode": scope.mode,
            "paper": scope.paper,
            "account_id": scope.account_id,
            "cash": str(_value(account, "cash") or ""),
            "equity": str(_value(account, "equity") or ""),
            "buying_power": str(_value(account, "buying_power") or ""),
        }


def _has_reference_price(activity: Mapping[str, Any]) -> bool:
    """True when the activity already carries an order-arrival reference price."""
    for source in (activity, activity.get("metadata")):
        if not isinstance(source, Mapping):
            continue
        for key in ("reference_price", "arrival_price"):
            if _positive_decimal(source.get(key)) is not None:
                return True
    return False


def _value(item: Any, *names: str) -> Any:
    """Read the first present field from an SDK model or mapping."""
    for name in names:
        if isinstance(item, Mapping):
            if name in item and item[name] is not None:
                return item[name]
        else:
            value = getattr(item, name, None)
            if value is not None:
                return value
    return None
