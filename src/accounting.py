"""Fill-truth account accounting for the Alpaca micro-live bot.

The ledger is deliberately boring: broker activities are immutable raw facts,
normalized transactions are immutable derived facts, and every balance is a
deterministic replay over those facts.  SQLite is used only as durable storage;
all arithmetic is :class:`decimal.Decimal`.

There is no balancing plug.  An opening cash balance and opening time are
persisted explicitly, and an empty opening inventory is accepted only when the
caller confirms it.  Unknown activities and unvalued crypto-coin fees remain
visible as reconciliation gaps instead of being treated as zero.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote
from zoneinfo import ZoneInfo

import config
from src.treasury_sweep import settlement_date


SCHEMA_VERSION = 1
_ZERO = Decimal("0")
_EPS = Decimal("0.00000001")
_BPS = Decimal("10000")
# A fill timestamped more than this far in the future cannot be trusted: it is
# reported as a reconciliation gap and blocks promotion (fail closed).
_FUTURE_FILL_TOLERANCE = timedelta(seconds=60)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FILL_TYPES = {"FILL"}
_CASH_TYPES = {"FEE", "DIV", "INT", "DEP", "WD"}
_KNOWN_TYPES = _FILL_TYPES | _CASH_TYPES | {"CFEE"}
# Exchange session timezone used for T+1 settlement dates (never UTC day math:
# a 00:30 UTC fill is still the PREVIOUS trading day in New York).
_NEW_YORK = ZoneInfo("America/New_York")
_CARRY_SOURCE = "sgov_sweep"


class AccountingError(RuntimeError):
    """Base class for ledger failures."""


class AccountingValidationError(AccountingError):
    """The caller supplied malformed or unsafe accounting input."""


class AccountingConflictError(AccountingError):
    """An immutable broker activity id was reused with a changed payload."""


class AccountingMetadataError(AccountingError):
    """The ledger is missing metadata or was opened for the wrong scope."""


class AccountingReadOnlyError(AccountingError):
    """A write was attempted through a read-only ledger handle."""


@dataclass(frozen=True)
class AccountScope:
    """Immutable broker-account identity used to isolate all ledger records."""

    mode: str
    account_id: str

    def __post_init__(self) -> None:
        mode = str(self.mode).strip().lower()
        account_id = str(self.account_id).strip()
        if mode not in {"paper", "live"}:
            raise AccountingValidationError("account_scope.mode must be 'paper' or 'live'.")
        if not account_id:
            raise AccountingValidationError("account_scope.account_id must not be empty.")
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "account_id", account_id)

    @property
    def paper(self) -> bool:
        return self.mode == "paper"

    @property
    def key(self) -> str:
        return f"{self.mode}:{self.account_id}"

    @classmethod
    def from_value(cls, value: "AccountScope | Mapping[str, Any] | str") -> "AccountScope":
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            return cls(mode=value.get("mode", ""), account_id=value.get("account_id", ""))
        if isinstance(value, str):
            mode, separator, account_id = value.partition(":")
            if not separator:
                raise AccountingValidationError(
                    "account_scope string must be 'paper:<account_id>' or 'live:<account_id>'."
                )
            return cls(mode=mode, account_id=account_id)
        raise AccountingValidationError("account_scope must be AccountScope, mapping, or string.")

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "paper": self.paper, "account_id": self.account_id}


@dataclass(frozen=True)
class IngestionResult:
    inserted: int = 0
    duplicates: int = 0
    malformed: int = 0
    unreconciled: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "inserted": self.inserted,
            "duplicates": self.duplicates,
            "malformed": self.malformed,
            "unreconciled": self.unreconciled,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    ok: bool
    cash_ok: bool
    positions_ok: bool
    cash_delta: Decimal | None
    position_deltas: dict[str, dict[str, Any]]
    unreconciled_activities: tuple[dict[str, Any], ...]
    issues: tuple[str, ...]
    snapshot_at: datetime
    scope: AccountScope

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "cash_ok": self.cash_ok,
            "positions_ok": self.positions_ok,
            "cash_delta": _decimal_text(self.cash_delta),
            "position_deltas": _jsonable(self.position_deltas),
            "unreconciled_activities": _jsonable(self.unreconciled_activities),
            "issues": list(self.issues),
            "snapshot_at": _datetime_text(self.snapshot_at),
            "scope_mode": self.scope.mode,
            "paper": self.scope.paper,
            "account_id": self.scope.account_id,
        }


@dataclass(frozen=True)
class TradingEvidence:
    """Promotion-grade evidence derived from replayed fill truth (never a CSV).

    ``realized_pnl`` is the ledger's FIFO realized trading PnL **net of** every
    valued fee (embedded fill fees, ``FEE`` activities and valued ``CFEE`` coin
    fees), in exact :class:`~decimal.Decimal` arithmetic.  ``slippage_bps_p95``
    is computed per fill from the reference price recorded at order arrival; a
    fill without a usable reference price is excluded (never assumed 0 bps) and
    only counted in ``reference_price_count``.

    ``missing_reference_price_count`` is the number of fills that carry NO
    usable order-arrival reference price (``fill_count -
    reference_price_count``). It exists so a promotion gate can never mistake
    "no measurable slippage" for "zero slippage": the count is reported and the
    fill truth is treated as unverified (SPEC-W1-11 I4).

    ``realized_pnl`` is TRADING-only PnL: passive carry (ALL dividends, ALL cash
    interest, plus realized PnL and fees on the sweep symbol) is reported
    separately in ``carry_pnl`` and is **excluded** from ``realized_pnl`` so
    rate income can never be presented as trading alpha (SPEC-W2-05 I3).
    ``trading_pnl`` restates the same figure and
    ``total_pnl == trading_pnl + carry_pnl``. Sweep-symbol fills are excluded
    from ``fill_count`` / the slippage distribution and counted in
    ``carry_fill_count`` instead: a treasury rotation is not a trading fill and
    cannot earn a promotion on its own.
    """

    fill_count: int
    realized_pnl: Decimal
    pnl_source: str
    slippage_bps_p95: float | None
    unreconciled_count: int
    reconciliation_gaps: tuple[str, ...]
    window_start: datetime | None
    window_end: datetime | None
    reference_price_count: int = 0
    missing_reference_price_count: int = 0
    # -- carry vs trading split (SPEC-W2-05) ---------------------------------
    carry_pnl: Decimal = _ZERO
    trading_pnl: Decimal = _ZERO
    total_pnl: Decimal = _ZERO
    carry_fill_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "fill_count": self.fill_count,
            "realized_pnl": _decimal_text(self.realized_pnl),
            "pnl_source": self.pnl_source,
            "slippage_bps_p95": self.slippage_bps_p95,
            "unreconciled_count": self.unreconciled_count,
            "reconciliation_gaps": list(self.reconciliation_gaps),
            "window_start": _datetime_text(self.window_start) if self.window_start else None,
            "window_end": _datetime_text(self.window_end) if self.window_end else None,
            "reference_price_count": self.reference_price_count,
            "missing_reference_price_count": self.missing_reference_price_count,
            "carry_pnl": _decimal_text(self.carry_pnl),
            "trading_pnl": _decimal_text(self.trading_pnl),
            "total_pnl": _decimal_text(self.total_pnl),
            "carry_fill_count": self.carry_fill_count,
            "carry_excluded_from_promotion": True,
        }


def canonical_symbol(symbol: object) -> str:
    """Canonicalize Alpaca symbols, including ``BTCUSD`` -> ``BTC/USD``."""
    value = str(symbol or "").strip().upper().replace("-", "/")
    if not value:
        return ""
    if "/" in value:
        base, quoteccy = value.split("/", 1)
        return f"{base}/{quoteccy}"
    for quoteccy in ("USDT", "USDC", "USD"):
        if value.endswith(quoteccy) and len(value) > len(quoteccy):
            return f"{value[: -len(quoteccy)]}/{quoteccy}"
    return value


def _decimal(value: Any, field: str, *, required: bool = False) -> Decimal | None:
    if value is None or value == "":
        if required:
            raise AccountingValidationError(f"{field} is required.")
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise AccountingValidationError(f"{field} is not a decimal number: {value!r}.") from exc
    if not parsed.is_finite():
        raise AccountingValidationError(f"{field} must be finite, got {value!r}.")
    return parsed


def _positive(value: Any, field: str) -> Decimal:
    parsed = _decimal(value, field, required=True)
    assert parsed is not None
    if parsed <= _ZERO:
        raise AccountingValidationError(f"{field} must be positive, got {value!r}.")
    return parsed


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _parse_decimal_text(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _datetime_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any, field: str) -> tuple[datetime, bool]:
    """Return an aware UTC timestamp and whether the source was date-only."""
    if value is None or value == "":
        raise AccountingValidationError(f"{field} is required.")
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise AccountingValidationError(f"{field} must be timezone-aware.")
        return value.astimezone(timezone.utc), False
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc), True

    text = str(value).strip()
    if _DATE_ONLY_RE.match(text):
        try:
            parsed_date = date.fromisoformat(text)
        except ValueError as exc:
            raise AccountingValidationError(f"{field} is not a valid date: {value!r}.") from exc
        return datetime.combine(parsed_date, time.min, tzinfo=timezone.utc), True
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AccountingValidationError(f"{field} is not an ISO-8601 timestamp: {value!r}.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise AccountingValidationError(f"{field} must include a timezone offset.")
    return parsed.astimezone(timezone.utc), False


def _as_of_utc(value: datetime | str | date | None) -> datetime:
    """Normalize an ``as_of`` clock; date-only means end of that UTC day."""
    if value is None:
        return datetime.now(timezone.utc)
    parsed, date_only = _parse_timestamp(value, "as_of")
    if date_only:
        return datetime.combine(
            parsed.date(), time(23, 59, 59, 999999), tzinfo=timezone.utc
        )
    return parsed


def _first(mapping: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in mapping and mapping[name] not in (None, ""):
            return mapping[name]
    return None


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _transaction_date(row: sqlite3.Row) -> date:
    """Calendar date of a transaction row (UTC date as recorded)."""
    text = str(row["occurred_at"])
    try:
        return date.fromisoformat(text[:10])
    except ValueError:  # pragma: no cover -- timestamps are validated on ingest
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.astimezone(_NEW_YORK).date()


def _carry_row(
    row: sqlite3.Row,
    *,
    symbol: str,
    kind: str,
    qty: Decimal | None = None,
    price: Decimal | None = None,
    dividends: Decimal = _ZERO,
    interest: Decimal = _ZERO,
    realized_carry: Decimal = _ZERO,
) -> dict[str, Any]:
    """One row of the SEPARATE carry ledger (SPEC-W2-05 accounting contract)."""
    return {
        "date": _transaction_date(row).isoformat(),
        "symbol": canonical_symbol(symbol) or "UNKNOWN",
        "kind": kind,
        "qty": qty,
        "price": price,
        "dividends": dividends,
        "interest": interest,
        "realized_carry": realized_carry,
        "source": _CARRY_SOURCE,
    }


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, datetime):
        return _datetime_text(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


_REFERENCE_PRICE_KEYS = ("reference_price", "arrival_price")


def _fill_reference_price(raw_json: str | None) -> Decimal | None:
    """Return the order-arrival reference price recorded on a fill, if any."""
    if not raw_json:
        return None
    try:
        raw = json.loads(raw_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(raw, Mapping):
        return None

    def _pick(source: Mapping[str, Any]) -> Decimal | None:
        for key in _REFERENCE_PRICE_KEYS:
            value = source.get(key)
            if value in (None, ""):
                continue
            try:
                parsed = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if parsed.is_finite() and parsed > _ZERO:
                return parsed
        return None

    found = _pick(raw)
    if found is not None:
        return found
    metadata = raw.get("metadata")
    if isinstance(metadata, Mapping):
        return _pick(metadata)
    return None


def _percentile95(values: Sequence[float]) -> float | None:
    """Nearest-rank p95 (same definition as the historical slippage gate)."""
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    rank = max(0, int(round(0.95 * (len(ordered) - 1))))
    return float(ordered[rank])


def _normalise_activity(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise AccountingValidationError("each activity must be a mapping.")
    activity = dict(raw)
    activity_id = str(_first(activity, "id", "activity_id") or "").strip()
    if not activity_id or activity_id.lower() == "none":
        raise AccountingValidationError("activity id is required; synthetic ids are not accepted.")

    activity_type = str(
        _first(activity, "activity_type", "type", "activityType") or ""
    ).strip().upper()
    if not activity_type:
        raise AccountingValidationError(f"activity {activity_id} has no activity type.")
    occurred_at, date_only = _parse_timestamp(
        _first(activity, "transaction_time", "date", "timestamp", "created_at", "time"),
        "activity timestamp",
    )
    symbol = canonical_symbol(_first(activity, "symbol", "asset_symbol"))
    side = str(_first(activity, "side", "order_side") or "").strip().lower()
    qty = _decimal(_first(activity, "qty", "quantity", "filled_qty"), "qty")
    price = _decimal(_first(activity, "price", "filled_price"), "price")
    amount = _decimal(_first(activity, "amount", "net_amount", "cash_amount"), "amount")
    fee_usd = _decimal(
        _first(activity, "fee_usd", "fee_amount_usd", "usd_value", "fee_value_usd"),
        "fee_usd",
    )
    conversion_rate = _decimal(
        _first(activity, "conversion_rate", "usd_conversion_rate", "fee_rate"),
        "conversion_rate",
    )
    fee_currency = str(_first(activity, "fee_currency", "currency") or "").strip().upper()

    fee_qty: Decimal | None = None
    cash_delta = _ZERO
    embedded_fee = _ZERO
    flags: list[str] = []
    priority = 50

    if activity_type in _FILL_TYPES:
        if not symbol:
            raise AccountingValidationError(f"FILL {activity_id} has no symbol.")
        if side not in {"buy", "sell"}:
            raise AccountingValidationError(f"FILL {activity_id} side must be buy or sell.")
        if qty is None or qty <= _ZERO:
            raise AccountingValidationError(f"FILL {activity_id} qty must be positive.")
        if price is None or price <= _ZERO:
            raise AccountingValidationError(f"FILL {activity_id} price must be positive.")
        notional = qty * price
        embedded_fee_value = _decimal(_first(activity, "fees", "fee"), "fees")
        if embedded_fee_value is not None:
            if embedded_fee_value < _ZERO:
                raise AccountingValidationError(f"FILL {activity_id} fees must be non-negative.")
            embedded_fee = embedded_fee_value
        cash_delta = (-notional if side == "buy" else notional) - embedded_fee
        priority = 10 if side == "buy" else 20
    elif activity_type == "FEE":
        fee_amount = _decimal(_first(activity, "fee_amount", "amount", "net_amount"), "fee amount")
        if fee_amount is None:
            raise AccountingValidationError(f"FEE {activity_id} has no amount.")
        cash_delta = -abs(fee_amount)
        embedded_fee = abs(fee_amount)
        fee_usd = embedded_fee
        priority = 30
    elif activity_type == "CFEE":
        raw_fee_qty = _decimal(_first(activity, "qty", "quantity"), "fee qty")
        if raw_fee_qty is None and amount is not None and fee_currency not in {"", "USD", "US$"}:
            raw_fee_qty = abs(amount)
        if raw_fee_qty is None and amount is not None and symbol and symbol != "USD":
            raw_fee_qty = abs(amount)
        if raw_fee_qty is not None:
            if not symbol:
                raise AccountingValidationError(f"CFEE {activity_id} has no symbol.")
            if raw_fee_qty == _ZERO:
                raise AccountingValidationError(f"CFEE {activity_id} fee qty must be non-zero.")
            fee_qty = abs(raw_fee_qty)
            if fee_usd is None and conversion_rate is not None:
                fee_usd = fee_qty * conversion_rate
            elif fee_usd is None and price is not None and price > _ZERO:
                fee_usd = fee_qty * price
            if fee_usd is None:
                flags.append("coin_fee_valuation_unavailable")
            cash_delta = _ZERO
        else:
            fee_amount = _decimal(_first(activity, "fee_amount", "net_amount", "amount"), "fee amount")
            if fee_amount is None:
                raise AccountingValidationError(f"CFEE {activity_id} has no quantity or amount.")
            if not symbol and fee_currency not in {"", "USD", "US$"}:
                raise AccountingValidationError(f"CFEE {activity_id} has no symbol.")
            cash_delta = -abs(fee_amount)
            embedded_fee = abs(fee_amount)
            fee_usd = embedded_fee
        priority = 30
    elif activity_type in {"DIV", "INT", "DEP", "WD"}:
        amount_value = _decimal(_first(activity, "amount", "net_amount", "cash_amount"), "amount")
        if amount_value is None:
            raise AccountingValidationError(f"{activity_type} {activity_id} has no amount.")
        cash_delta = amount_value if activity_type in {"DIV", "INT", "DEP"} else -abs(amount_value)
        priority = 40
    else:
        flags.append("unknown_or_corporate_action")
        priority = 50

    if amount is not None and not amount.is_finite():
        raise AccountingValidationError(f"activity {activity_id} amount is not finite.")
    if fee_usd is not None and fee_usd < _ZERO:
        raise AccountingValidationError(f"activity {activity_id} fee_usd must be non-negative.")

    return {
        "activity_id": activity_id,
        "activity_type": activity_type,
        "occurred_at": occurred_at,
        "date_only": date_only,
        "symbol": symbol or None,
        "side": side or None,
        "qty": qty,
        "price": price,
        "cash_delta": cash_delta,
        "fee_usd": fee_usd,
        "fee_currency": fee_currency or None,
        "fee_qty": fee_qty,
        "embedded_fee": embedded_fee,
        "priority": priority,
        "flags": tuple(flags),
        "raw": activity,
        "raw_json": _canonical_json(activity),
    }


class AccountingLedger:
    """Durable, immutable, scope-bound activity ledger with deterministic replay."""

    def __init__(
        self,
        path: str | Path,
        account_scope: AccountScope | Mapping[str, Any] | str | None = None,
        opening_cash: Decimal | float | int | str | None = None,
        start_at: datetime | str | None = None,
        *,
        empty_start_confirmed: bool = False,
        strategy_fingerprint: str | None = None,
        config_fingerprint: str | None = None,
        _readonly: bool = False,
        _existing_only: bool = False,
    ) -> None:
        self.path = Path(path)
        self._readonly = bool(_readonly)
        self._existing_only = bool(_existing_only)
        if self._readonly and self._existing_only:
            raise AccountingValidationError("read-only and existing-only modes are mutually exclusive.")
        if self._readonly and not self.path.exists():
            raise AccountingMetadataError(f"accounting database does not exist: {self.path}")
        if not self._readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)

        self._conn = self._connect()
        try:
            if not self._readonly and not self._existing_only:
                self._ensure_schema()
            self._metadata = self._load_metadata(required=self._existing_only or self._readonly)
            if self._metadata is None:
                self._bootstrap(
                    account_scope=account_scope,
                    opening_cash=opening_cash,
                    start_at=start_at,
                    empty_start_confirmed=empty_start_confirmed,
                    strategy_fingerprint=strategy_fingerprint,
                    config_fingerprint=config_fingerprint,
                )
                self._metadata = self._load_metadata(required=True)
            else:
                self._verify_existing(
                    account_scope=account_scope,
                    opening_cash=opening_cash,
                    start_at=start_at,
                    empty_start_confirmed=empty_start_confirmed,
                )
            assert self._metadata is not None
            self.scope = AccountScope(
                mode=self._metadata["scope_mode"], account_id=self._metadata["account_id"]
            )
        except Exception:
            self._conn.close()
            raise

    # -- opening / schema ---------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self._readonly:
            uri = f"file:{quote(str(self.path.resolve()))}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30.0)
        else:
            connection = sqlite3.connect(str(self.path), isolation_level=None, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def _ensure_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS activities (
                activity_id TEXT PRIMARY KEY,
                activity_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                date_only INTEGER NOT NULL,
                payload_hash TEXT NOT NULL,
                raw_json TEXT NOT NULL,
                ingested_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transactions (
                tx_id TEXT PRIMARY KEY,
                activity_id TEXT NOT NULL UNIQUE REFERENCES activities(activity_id),
                activity_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                date_only INTEGER NOT NULL,
                priority INTEGER NOT NULL,
                symbol TEXT,
                canonical_symbol TEXT,
                side TEXT,
                qty TEXT,
                price TEXT,
                cash_delta TEXT NOT NULL,
                fee_usd TEXT,
                fee_currency TEXT,
                fee_qty TEXT,
                embedded_fee TEXT NOT NULL,
                flags_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_transactions_order
                ON transactions(occurred_at, date_only, priority, activity_id);
            CREATE TABLE IF NOT EXISTS snapshots (
                snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_snapshots_captured_at
                ON snapshots(captured_at DESC, snapshot_id DESC);
            -- Order-arrival reference prices recovered from the order-ACK log
            -- (SPEC-W1-11). Deliberately a SEPARATE table: the attached value is
            -- derived metadata, so it must never change the immutable broker
            -- payload hash of the activity it belongs to (which would turn an
            -- idempotent re-sync into a conflict) and it can be backfilled onto
            -- fills ingested before reference capture existed.
            CREATE TABLE IF NOT EXISTS fill_references (
                activity_id TEXT PRIMARY KEY,
                reference_price TEXT NOT NULL,
                source TEXT,
                match_kind TEXT,
                recorded_at TEXT NOT NULL
            );
            """
        )

    def _bootstrap(
        self,
        *,
        account_scope: AccountScope | Mapping[str, Any] | str | None,
        opening_cash: Decimal | float | int | str | None,
        start_at: datetime | str | None,
        empty_start_confirmed: bool,
        strategy_fingerprint: str | None,
        config_fingerprint: str | None,
    ) -> None:
        if not empty_start_confirmed:
            raise AccountingMetadataError(
                "bootstrap requires empty_start_confirmed=True; empty opening inventory is never assumed."
            )
        if account_scope is None:
            raise AccountingMetadataError("bootstrap requires an explicit AccountScope.")
        if opening_cash is None or start_at is None:
            raise AccountingMetadataError("bootstrap requires explicit opening_cash and start_at.")

        scope = AccountScope.from_value(account_scope)
        cash = _decimal(opening_cash, "opening_cash", required=True)
        assert cash is not None
        if cash < _ZERO:
            raise AccountingValidationError("opening_cash must be non-negative.")
        start, date_only = _parse_timestamp(start_at, "start_at")
        if date_only:
            raise AccountingValidationError("start_at must be a timezone-aware timestamp, not date-only.")

        rows = {
            "schema_version": str(SCHEMA_VERSION),
            "scope_mode": scope.mode,
            "account_id": scope.account_id,
            "account_scope": scope.key,
            "opening_cash": _decimal_text(cash) or "0",
            "start_at": _datetime_text(start),
            "empty_start_confirmed": "true",
            "created_at": _datetime_text(datetime.now(timezone.utc)),
            "strategy_fingerprint": str(strategy_fingerprint or ""),
            "config_fingerprint": str(config_fingerprint or ""),
        }
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self._conn.execute("SELECT COUNT(*) AS n FROM metadata").fetchone()["n"]
            if existing:
                raise AccountingMetadataError("accounting metadata already exists; refusing bootstrap.")
            self._conn.executemany(
                "INSERT INTO metadata(key, value) VALUES(?, ?)", sorted(rows.items())
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def _load_metadata(self, *, required: bool) -> dict[str, str] | None:
        try:
            rows = self._conn.execute("SELECT key, value FROM metadata").fetchall()
        except sqlite3.OperationalError as exc:
            if required:
                raise AccountingMetadataError("accounting metadata is missing.") from exc
            return None
        metadata = {str(row["key"]): str(row["value"]) for row in rows}
        if not metadata:
            if required:
                raise AccountingMetadataError("accounting metadata is missing.")
            return None
        if metadata.get("schema_version") != str(SCHEMA_VERSION):
            raise AccountingMetadataError(
                f"unsupported accounting schema version: {metadata.get('schema_version')!r}."
            )
        return metadata

    def _verify_existing(
        self,
        *,
        account_scope: AccountScope | Mapping[str, Any] | str | None,
        opening_cash: Decimal | float | int | str | None,
        start_at: datetime | str | None,
        empty_start_confirmed: bool,
    ) -> None:
        assert self._metadata is not None
        if account_scope is not None:
            scope = AccountScope.from_value(account_scope)
            if scope.key != self._metadata["account_scope"]:
                raise AccountingMetadataError(
                    f"account scope mismatch: database is {self._metadata['account_scope']!r}, "
                    f"caller supplied {scope.key!r}."
                )
        if opening_cash is not None:
            cash = _decimal(opening_cash, "opening_cash", required=True)
            if _decimal_text(cash) != self._metadata["opening_cash"]:
                raise AccountingMetadataError("opening_cash does not match immutable ledger metadata.")
        if start_at is not None:
            start, _ = _parse_timestamp(start_at, "start_at")
            if _datetime_text(start) != self._metadata["start_at"]:
                raise AccountingMetadataError("start_at does not match immutable ledger metadata.")
        if empty_start_confirmed and self._metadata["empty_start_confirmed"] != "true":
            raise AccountingMetadataError("empty-start confirmation does not match ledger metadata.")

    @classmethod
    def open_existing(cls, path: str | Path) -> "AccountingLedger":
        """Open an initialized ledger without creating or bootstrapping anything."""
        return cls(path, _existing_only=True)

    @classmethod
    def open_readonly(
        cls,
        path: str | Path,
        *,
        scope: AccountScope | Mapping[str, Any] | str | None = None,
    ) -> "AccountingLedger":
        """Open an initialized ledger through SQLite read-only mode (dashboard safe).

        The handle never creates, bootstraps, or mutates the database (SQLite
        ``mode=ro`` plus the in-memory write guards).  ``scope``, when supplied,
        must match the immutable account scope recorded in the ledger.  A
        missing, corrupt, or schema-mismatched ledger raises
        :class:`AccountingError` rather than degrading to an empty result.
        """
        scope_value = AccountScope.from_value(scope) if scope is not None else None
        try:
            return cls(path, scope_value, _readonly=True)
        except AccountingError:
            raise
        except sqlite3.Error as exc:
            raise AccountingError(
                f"accounting ledger at {path} is unreadable: {exc}"
            ) from exc
        except OSError as exc:
            raise AccountingError(
                f"accounting ledger at {path} cannot be opened: {exc}"
            ) from exc

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "AccountingLedger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- ingestion ----------------------------------------------------------

    def ingest_activities(self, activities: Iterable[Mapping[str, Any]]) -> IngestionResult:
        """Atomically ingest broker activities; malformed or changed batches roll back."""
        if self._readonly:
            raise AccountingReadOnlyError("ingest_activities is unavailable on a read-only ledger.")
        batch = list(activities)
        if not batch:
            return IngestionResult(unreconciled=len(self.unreconciled_activities()))

        normalised: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for raw in batch:
            item = _normalise_activity(raw)
            activity_id = item["activity_id"]
            if activity_id in seen_ids:
                raise AccountingValidationError(
                    f"batch contains duplicate activity id {activity_id!r}."
                )
            seen_ids.add(activity_id)
            normalised.append(item)

        inserted = 0
        duplicates = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for item in normalised:
                payload_hash = hashlib.sha256(item["raw_json"].encode("utf-8")).hexdigest()
                existing = self._conn.execute(
                    "SELECT payload_hash FROM activities WHERE activity_id = ?",
                    (item["activity_id"],),
                ).fetchone()
                if existing is not None:
                    if existing["payload_hash"] != payload_hash:
                        raise AccountingConflictError(
                            f"activity id {item['activity_id']!r} was reused with a changed payload."
                        )
                    duplicates += 1
                    continue

                self._conn.execute(
                    """
                    INSERT INTO activities(
                        activity_id, activity_type, occurred_at, date_only,
                        payload_hash, raw_json, ingested_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["activity_id"],
                        item["activity_type"],
                        _datetime_text(item["occurred_at"]),
                        1 if item["date_only"] else 0,
                        payload_hash,
                        item["raw_json"],
                        _datetime_text(datetime.now(timezone.utc)),
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO transactions(
                        tx_id, activity_id, activity_type, occurred_at, date_only,
                        priority, symbol, canonical_symbol, side, qty, price,
                        cash_delta, fee_usd, fee_currency, fee_qty, embedded_fee,
                        flags_json, payload_hash
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"tx:{item['activity_id']}",
                        item["activity_id"],
                        item["activity_type"],
                        _datetime_text(item["occurred_at"]),
                        1 if item["date_only"] else 0,
                        item["priority"],
                        item["symbol"],
                        canonical_symbol(item["symbol"]) if item["symbol"] else None,
                        item["side"],
                        _decimal_text(item["qty"]),
                        _decimal_text(item["price"]),
                        _decimal_text(item["cash_delta"]) or "0",
                        _decimal_text(item["fee_usd"]),
                        item["fee_currency"],
                        _decimal_text(item["fee_qty"]),
                        _decimal_text(item["embedded_fee"]) or "0",
                        _canonical_json(item["flags"]),
                        payload_hash,
                    ),
                )
                inserted += 1
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

        replay = self._replay()
        return IngestionResult(
            inserted=inserted,
            duplicates=duplicates,
            malformed=0,
            unreconciled=len(replay["unreconciled"]),
        )

    # -- deterministic replay ----------------------------------------------

    def _load_transactions(self) -> list[sqlite3.Row]:
        return list(
            self._conn.execute(
                """
                SELECT t.*, a.raw_json
                FROM transactions t
                JOIN activities a ON a.activity_id = t.activity_id
                ORDER BY t.occurred_at, t.date_only, t.priority, t.activity_id
                """
            ).fetchall()
        )

    @staticmethod
    def _sort_key(row: sqlite3.Row) -> tuple[str, int, str]:
        occurred = row["occurred_at"]
        if row["date_only"]:
            occurred = occurred.replace("T00:00:00", "T23:59:59.999999")
        return (occurred, int(row["priority"]), row["activity_id"])

    def _replay(self) -> dict[str, Any]:
        cash = Decimal(self._metadata["opening_cash"])
        realised = _ZERO
        fees_paid = _ZERO
        embedded_fees = _ZERO
        coin_fee_cost_basis = _ZERO
        # Carry vs trading split (SPEC-W2-05 I3): passive income (dividends,
        # cash interest) and sweep-symbol realized PnL/fees belong to CARRY.
        # Everything else is trading alpha. Keeping the per-symbol maps means
        # the split is derived from the same immutable facts as the total, not
        # from a second (drift-prone) pass over the ledger.
        realised_by_symbol: dict[str, Decimal] = {}
        fees_by_symbol: dict[str, Decimal] = {}
        dividends = _ZERO
        interest = _ZERO
        carry_symbol = canonical_symbol(getattr(config, "SWEEP_SYMBOL", "SGOV"))
        carry_rows: list[dict[str, Any]] = []
        lots: dict[str, deque[list[Decimal]]] = {}
        unreconciled: list[dict[str, Any]] = []
        deferred_date_only_coin_fees: list[tuple[sqlite3.Row, Decimal, list[str]]] = []
        rows = sorted(self._load_transactions(), key=self._sort_key)

        for row in rows:
            activity_type = row["activity_type"]
            symbol = row["canonical_symbol"] or ""
            flags = json.loads(row["flags_json"] or "[]")
            cash_delta = Decimal(row["cash_delta"] or "0")
            qty = _parse_decimal_text(row["qty"])
            price = _parse_decimal_text(row["price"])
            fee_usd = _parse_decimal_text(row["fee_usd"])
            fee_qty = _parse_decimal_text(row["fee_qty"])
            embedded = Decimal(row["embedded_fee"] or "0")
            reasons: list[str] = []

            if activity_type == "FILL":
                assert qty is not None and price is not None and qty > _ZERO and price > _ZERO
                if row["side"] == "buy":
                    occurred_at = datetime.fromisoformat(
                        row["occurred_at"].replace("Z", "+00:00")
                    ).astimezone(timezone.utc)
                    lots.setdefault(symbol, deque()).append([qty, price, occurred_at])
                else:
                    remaining = qty
                    cost_basis = _ZERO
                    queue = lots.setdefault(symbol, deque())
                    while remaining > _EPS and queue:
                        lot = queue[0]
                        matched = min(remaining, lot[0])
                        cost_basis += matched * lot[1]
                        lot[0] -= matched
                        remaining -= matched
                        if lot[0] <= _EPS:
                            queue.popleft()
                    if remaining > _EPS:
                        reasons.append("sell_exceeds_replayed_inventory")
                    realised_delta = (qty - remaining) * price - cost_basis
                    realised += realised_delta
                    if symbol:
                        realised_by_symbol[symbol] = (
                            realised_by_symbol.get(symbol, _ZERO) + realised_delta
                        )
                        if carry_symbol and symbol == carry_symbol:
                            carry_rows.append(
                                _carry_row(
                                    row,
                                    symbol=symbol,
                                    kind="realized",
                                    qty=qty,
                                    price=price,
                                    realized_carry=realised_delta,
                                )
                            )
                cash += cash_delta
                fees_paid += embedded
                embedded_fees += embedded
                if embedded and symbol:
                    fees_by_symbol[symbol] = (
                        fees_by_symbol.get(symbol, _ZERO) + embedded
                    )
            elif activity_type == "FEE":
                cash += cash_delta
                if embedded:
                    fees_paid += embedded
                    if symbol:
                        fees_by_symbol[symbol] = (
                            fees_by_symbol.get(symbol, _ZERO) + embedded
                        )
            elif activity_type == "CFEE":
                cash += cash_delta
                if fee_qty is not None and fee_qty > _ZERO:
                    if row["date_only"]:
                        # Date-only CFEE rows carry no intraday ordering.  Consume
                        # them in a deterministic post-fill pass so a late-arriving
                        # fee can never be replayed before a buy that paid it.
                        deferred_date_only_coin_fees.append((row, fee_qty, reasons))
                    else:
                        remaining = fee_qty
                        cost_basis = _ZERO
                        queue = lots.setdefault(symbol, deque())
                        while remaining > _EPS and queue:
                            lot = queue[0]
                            matched = min(remaining, lot[0])
                            cost_basis += matched * lot[1]
                            lot[0] -= matched
                            remaining -= matched
                            if lot[0] <= _EPS:
                                queue.popleft()
                        if remaining > _EPS:
                            reasons.append("coin_fee_exceeds_replayed_inventory")
                        coin_fee_cost_basis += cost_basis
                if fee_usd is not None:
                    fees_paid += fee_usd
                    if symbol:
                        fees_by_symbol[symbol] = (
                            fees_by_symbol.get(symbol, _ZERO) + fee_usd
                        )
                if "coin_fee_valuation_unavailable" in flags:
                    reasons.append("coin_fee_valuation_unavailable")
            elif activity_type in {"DIV", "INT", "DEP", "WD"}:
                cash += cash_delta
                if activity_type == "DIV":
                    dividends += cash_delta
                    carry_rows.append(
                        _carry_row(
                            row,
                            symbol=symbol or "UNKNOWN",
                            kind="dividend",
                            dividends=cash_delta,
                        )
                    )
                elif activity_type == "INT":
                    interest += cash_delta
                    carry_rows.append(
                        _carry_row(
                            row,
                            symbol=symbol or "CASH",
                            kind="interest",
                            interest=cash_delta,
                        )
                    )
            else:
                reasons.append("unknown_or_corporate_action")

            if reasons:
                raw = {}
                try:
                    raw = json.loads(row["raw_json"])
                except (TypeError, ValueError):
                    raw = {}
                unreconciled.append(
                    {
                        "activity_id": row["activity_id"],
                        "activity_type": activity_type,
                        "occurred_at": row["occurred_at"],
                        "reasons": tuple(dict.fromkeys(reasons)),
                        "raw": raw,
                    }
                )

        for row, fee_qty, reasons in deferred_date_only_coin_fees:
            symbol = row["canonical_symbol"] or ""
            remaining = fee_qty
            cost_basis = _ZERO
            queue = lots.setdefault(symbol, deque())
            while remaining > _EPS and queue:
                lot = queue[0]
                matched = min(remaining, lot[0])
                cost_basis += matched * lot[1]
                lot[0] -= matched
                remaining -= matched
                if lot[0] <= _EPS:
                    queue.popleft()
            if remaining > _EPS:
                reasons.append("coin_fee_exceeds_replayed_inventory")
            coin_fee_cost_basis += cost_basis
            if reasons and not any(
                item["activity_id"] == row["activity_id"] for item in unreconciled
            ):
                unreconciled.append(
                    {
                        "activity_id": row["activity_id"],
                        "activity_type": row["activity_type"],
                        "occurred_at": row["occurred_at"],
                        "reasons": tuple(dict.fromkeys(reasons)),
                        "raw": json.loads(row["raw_json"]),
                    }
                )

        positions: dict[str, dict[str, Any]] = {}
        cost_basis_total = _ZERO
        for symbol, queue in lots.items():
            open_qty = sum((lot[0] for lot in queue), _ZERO)
            if open_qty <= _EPS:
                continue
            cost_basis = sum((lot[0] * lot[1] for lot in queue), _ZERO)
            acquired_times = sorted(lot[2] for lot in queue)
            positions[symbol] = {
                "qty": open_qty,
                "avg_price": cost_basis / open_qty,
                "cost_basis": cost_basis,
                "market_value": None,
                "acquired_at": acquired_times[0],
                "latest_buy_at": acquired_times[-1],
            }
            cost_basis_total += cost_basis

        # ``carry_pnl`` = ALL dividends + ALL cash interest + realized
        # sweep-symbol PnL (net of that symbol's fees). Passive income is carry
        # no matter which instrument paid it, so the trading figure stays pure
        # alpha. ``trading_pnl`` is the residual, so carry can never be counted
        # as alpha by construction.
        realized_carry = realised_by_symbol.get(carry_symbol, _ZERO) - fees_by_symbol.get(
            carry_symbol, _ZERO
        )
        carry_pnl = dividends + interest + realized_carry
        total_pnl = realised - fees_paid + dividends + interest
        trading_pnl = total_pnl - carry_pnl

        balances = {
            "cash": cash,
            "opening_cash": Decimal(self._metadata["opening_cash"]),
            "realized_pnl": realised,
            "realized_pnl_by_symbol": dict(realised_by_symbol),
            "fees_paid": fees_paid,
            "fees_by_symbol": dict(fees_by_symbol),
            "embedded_fees": embedded_fees,
            "coin_fee_cost_basis": coin_fee_cost_basis,
            "positions_cost_basis": cost_basis_total,
            "equity_basis": cash + cost_basis_total,
            "equity_market_value": None,
            # SPEC-W2-05 I3: carry on its own line, trading as the residual.
            "dividends": dividends,
            "interest": interest,
            "carry_pnl": carry_pnl,
            "trading_pnl": trading_pnl,
            "total_pnl": total_pnl,
            "carry_symbol": carry_symbol,
            "carry_source": _CARRY_SOURCE,
            "unreconciled_count": len(unreconciled),
            "fee_valuation_unavailable_count": sum(
                1
                for item in unreconciled
                if "coin_fee_valuation_unavailable" in item["reasons"]
            ),
        }
        return {
            "balances": balances,
            "positions": positions,
            "unreconciled": unreconciled,
            "carry_rows": carry_rows,
        }

    def rebuild(self) -> dict[str, Any]:
        """Recompute derived state from immutable facts; returns the full summary."""
        return self.summary()

    # -- read API -----------------------------------------------------------

    def positions(self) -> dict[str, dict[str, Any]]:
        return self._replay()["positions"]

    def position_age_days(
        self,
        symbol: str,
        *,
        as_of: datetime | str | None = None,
    ) -> Decimal | None:
        """Age in days of the oldest open lot for ``symbol`` (None when flat)."""
        position = self.positions().get(canonical_symbol(symbol))
        if not position:
            return None
        if as_of is None:
            current = datetime.now(timezone.utc)
        else:
            current, date_only = _parse_timestamp(as_of, "as_of")
            if date_only:
                raise AccountingValidationError("as_of must be timezone-aware.")
        acquired = position.get("acquired_at")
        if not isinstance(acquired, datetime):
            return None
        age_seconds = Decimal(str((current - acquired).total_seconds()))
        return age_seconds / Decimal("86400")

    def balances(self) -> dict[str, Any]:
        return self._replay()["balances"]

    # -- settled cash / T+1 settlement (SPEC-W2-05 I2) -----------------------

    def unsettled_proceeds(
        self,
        *,
        as_of: datetime | str | date | None = None,
    ) -> Decimal:
        """Sale proceeds not yet settled at ``as_of`` (never sweepable).

        US equity sales settle T+1 on the XNYS calendar, so a sale is still
        unsettled until the START of its settlement day in New York. Crypto
        fills (symbol contains ``/``) settle immediately and are excluded.
        A ``None`` timestamp means "now"; a date-only value means the end of
        that calendar day (anything settling that day counts as settled).
        """
        current = _as_of_utc(as_of)
        current_day = current.astimezone(_NEW_YORK).date()
        total = _ZERO
        for row in sorted(self._load_transactions(), key=self._sort_key):
            if row["activity_type"] != "FILL" or row["side"] != "sell":
                continue
            symbol = row["canonical_symbol"] or ""
            if not symbol or "/" in symbol:
                continue  # crypto settles immediately: no T+1 hold
            occurred = datetime.fromisoformat(
                str(row["occurred_at"]).replace("Z", "+00:00")
            ).astimezone(timezone.utc)
            if occurred > current:
                # A sale after the query instant is not "proceeds yet"; a
                # point-in-time query must not reserve a future cash inflow.
                continue
            trade_day = (
                _transaction_date(row)
                if row["date_only"]
                else occurred.astimezone(_NEW_YORK).date()
            )
            if current_day >= settlement_date(trade_day):
                continue
            cash_delta = Decimal(row["cash_delta"] or "0")
            if cash_delta > _ZERO:
                total += cash_delta
        return total

    def settled_cash(
        self,
        *,
        as_of: datetime | str | date | None = None,
    ) -> Decimal:
        """Cash minus unsettled sale proceeds (the sweep's spendable balance).

        This is the number ``plan_sweep()`` may size against. Pass it as
        ``settled_cash`` WITHOUT also passing ``accounting_ledger`` (the plan
        would subtract the same unsettled proceeds twice -- safe, but it
        under-buys). Alternatively pass the raw broker cash and let the plan
        exclude the ledger's unsettled proceeds itself.
        """
        current = _as_of_utc(as_of)
        cash = self._replay()["balances"]["cash"]
        return cash - self.unsettled_proceeds(as_of=current)

    # -- carry vs trading PnL (SPEC-W2-05 I3) --------------------------------

    def carry_pnl(self) -> Decimal:
        """Passive carry only: dividends + cash interest + realized SGOV PnL."""
        return self._replay()["balances"]["carry_pnl"]

    def trading_pnl(self) -> Decimal:
        """Alpha only: ``total_pnl - carry_pnl`` (never includes carry)."""
        return self._replay()["balances"]["trading_pnl"]

    def total_pnl(self) -> Decimal:
        """Net realized total PnL including carry (fees deducted)."""
        return self._replay()["balances"]["total_pnl"]

    def carry_ledger(self) -> tuple[dict[str, Any], ...]:
        """Rows of the separate carry ledger (source ``"sgov_sweep"``).

        Each row is ``{date, symbol, kind, qty, price, dividends, interest,
        realized_carry, source}``; ``dividends + interest + realized_carry``
        across rows sums to ``carry_pnl`` before sweep-symbol fees (SGOV is
        commission-free at Alpaca, so in practice they are equal).
        """
        return tuple(self._replay()["carry_rows"])

    def trading_evidence(
        self,
        *,
        min_trades: int = 0,
        now: datetime | None = None,
    ) -> TradingEvidence:
        """Promotion evidence computed from replayed fill truth, read-only.

        - ``fill_count`` counts ``FILL`` activities only (order submissions are
          not fills and can never satisfy a promotion gate).
        - ``realized_pnl`` is Decimal FIFO realized trading PnL minus all valued
          fees (embedded fill fees, ``FEE`` and valued ``CFEE`` activities).
        - ``slippage_bps_p95`` uses ``|(fill_price - reference_price) /
          reference_price| * 10000`` per fill where the reference price was
          recorded at order arrival; fills without one are excluded and only
          counted in ``reference_price_count`` (never assumed 0 bps).
        - ``missing_reference_price_count`` reports how many fills therefore have
          NO measurable slippage at all, so a caller can fail closed instead of
          treating an empty slippage distribution as a passing one.
        - the reference price is taken from the broker payload when one is present
          there, otherwise from the ``fill_references`` table written by the
          read-only account sync (which matches ``order_acks_log.csv`` to fills).
        - ``reconciliation_gaps`` names every issue that must block promotion:
          ``future_dated_fill`` (clock-traveled fill), ``no_fills``,
          ``insufficient_fills`` (relative to ``min_trades``) and one
          ``unreconciled_activity:<id>`` entry per unreconciled activity.
        - ``realized_pnl`` is TRADING-only. ``SGOV`` sweep fills are not trading
          fills: they are excluded from ``fill_count`` / the slippage
          distribution and counted in ``carry_fill_count``; their dividends,
          cash interest and realized PnL are reported in ``carry_pnl`` and
          excluded from ``realized_pnl`` (SPEC-W2-05 I3, carry != alpha).
          ``total_pnl == trading_pnl + carry_pnl`` always holds.
        """
        try:
            minimum = int(min_trades)
        except (TypeError, ValueError) as exc:
            raise AccountingValidationError("min_trades must be an integer.") from exc
        if minimum < 0:
            raise AccountingValidationError("min_trades must be >= 0.")

        if now is None:
            current = datetime.now(timezone.utc)
        else:
            current, date_only = _parse_timestamp(now, "now")
            if date_only:
                raise AccountingValidationError("now must be timezone-aware.")

        replay = self._replay()
        balances = replay["balances"]
        rows = sorted(self._load_transactions(), key=self._sort_key)
        all_fill_rows = [row for row in rows if row["activity_type"] == "FILL"]
        # SPEC-W2-05 I3: a treasury sweep is carry, not alpha. Sweep-symbol
        # fills never count as promotion fills or as slippage evidence, and
        # their realized PnL is excluded from ``realized_pnl`` below.
        carry_symbol = str(balances.get("carry_symbol") or "")

        def _is_carry_fill(row: sqlite3.Row) -> bool:
            return bool(carry_symbol) and (row["canonical_symbol"] or "") == carry_symbol

        fill_rows = [row for row in all_fill_rows if not _is_carry_fill(row)]
        carry_fill_rows = [row for row in all_fill_rows if _is_carry_fill(row)]

        recorded_references = self.fill_references()
        slippages: list[float] = []
        reference_price_count = 0
        future_dated = False
        fill_times: list[datetime] = []
        for row in all_fill_rows:
            occurred_at = datetime.fromisoformat(
                str(row["occurred_at"]).replace("Z", "+00:00")
            ).astimezone(timezone.utc)
            if occurred_at > current + _FUTURE_FILL_TOLERANCE:
                future_dated = True
            if _is_carry_fill(row):
                continue
            fill_times.append(occurred_at)
            fill_price = _parse_decimal_text(row["price"])
            # A reference carried by the broker payload wins; the value recovered
            # from the order-ACK log is the fallback (SPEC-W1-11).
            reference_price = _fill_reference_price(row["raw_json"])
            if reference_price is None:
                reference_price = recorded_references.get(row["activity_id"], {}).get(
                    "reference_price"
                )
            if fill_price is None or fill_price <= _ZERO or reference_price is None:
                continue
            reference_price_count += 1
            slippages.append(
                float(abs((fill_price - reference_price) / reference_price) * _BPS)
            )

        gaps: list[str] = []
        if future_dated:
            gaps.append("future_dated_fill")
        if not fill_rows:
            gaps.append("no_fills")
        elif len(fill_rows) < minimum:
            gaps.append("insufficient_fills")
        gaps.extend(
            f"unreconciled_activity:{item['activity_id']}"
            for item in replay["unreconciled"]
        )

        # Carry vs trading truth (SPEC-W2-05): promotion evidence is the
        # trading figure only. ``total == trading + carry`` is verified here so
        # a future refactor cannot silently count rate income as alpha.
        carry_pnl = balances["carry_pnl"]
        trading_pnl = balances["trading_pnl"]
        total_pnl = balances["total_pnl"]
        if total_pnl != trading_pnl + carry_pnl:  # pragma: no cover -- invariant
            raise AccountingError(
                "carry/trading PnL split is inconsistent: "
                f"total={_decimal_text(total_pnl)} "
                f"trading={_decimal_text(trading_pnl)} "
                f"carry={_decimal_text(carry_pnl)}."
            )
        return TradingEvidence(
            fill_count=len(fill_rows),
            realized_pnl=trading_pnl,
            pnl_source="accounting_ledger",
            slippage_bps_p95=_percentile95(slippages),
            unreconciled_count=len(replay["unreconciled"]),
            reconciliation_gaps=tuple(gaps),
            window_start=min(fill_times) if fill_times else None,
            window_end=max(fill_times) if fill_times else None,
            reference_price_count=reference_price_count,
            missing_reference_price_count=max(
                0, len(fill_rows) - reference_price_count
            ),
            carry_pnl=carry_pnl,
            trading_pnl=trading_pnl,
            total_pnl=total_pnl,
            carry_fill_count=len(carry_fill_rows),
        )

    def activity_ids(self) -> frozenset[str]:
        """Return every activity id already recorded (read-only)."""
        return frozenset(
            row["activity_id"]
            for row in self._conn.execute("SELECT activity_id FROM activities")
        )

    def latest_activity_timestamp(self) -> datetime | None:
        """Newest aware UTC timestamp from the ``activities`` table.

        Returns ``None`` when the ledger holds no activities. The stored
        ``occurred_at`` text is normalized UTC ISO-8601 on ingest, so the
        SQL ``MAX`` is chronological; it is still parsed back through
        :func:`_parse_timestamp` so callers always get an aware UTC value.
        """
        row = self._conn.execute(
            "SELECT MAX(occurred_at) AS latest FROM activities"
        ).fetchone()
        if row is None:
            return None
        raw = row["latest"]
        if raw is None:
            return None
        parsed, _date_only = _parse_timestamp(str(raw), "occurred_at")
        return parsed

    def set_fill_references(self, references: Mapping[str, Any]) -> int:
        """Record order-arrival reference prices for known FILL activities.

        ``references`` maps ``activity_id`` to either a positive Decimal (or a
        string/float that parses to one) or a mapping with
        ``reference_price`` plus optional ``source``/``match_kind``. The value is
        stored in the dedicated ``fill_references`` table, so the immutable
        broker payload (and its hash) of the activity is never rewritten.

        Returns the number of references written.
        """
        if self._readonly:
            raise AccountingReadOnlyError(
                "set_fill_references is unavailable on a read-only ledger."
            )
        if not references:
            return 0
        rows: list[tuple[str, str, str | None, str | None, str]] = []
        known = self.activity_ids()
        recorded_at = _datetime_text(datetime.now(timezone.utc))
        for activity_id, payload in references.items():
            key = str(activity_id or "").strip()
            if not key:
                continue
            if isinstance(payload, Mapping):
                raw_value = payload.get("reference_price")
                source = payload.get("source")
                match_kind = payload.get("match_kind")
            else:
                raw_value, source, match_kind = payload, None, None
            price = _positive(raw_value, f"reference_price[{key}]")
            if key not in known:
                # A reference for an activity that is not in the ledger would be
                # unverifiable evidence; refuse it rather than store a dangling row.
                raise AccountingValidationError(
                    f"reference price for unknown activity {key!r}."
                )
            rows.append(
                (
                    key,
                    _decimal_text(price) or "0",
                    str(source) if source else None,
                    str(match_kind) if match_kind else None,
                    recorded_at,
                )
            )
        if not rows:
            return 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.executemany(
                """
                INSERT INTO fill_references(
                    activity_id, reference_price, source, match_kind, recorded_at
                ) VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(activity_id) DO UPDATE SET
                    reference_price = excluded.reference_price,
                    source = excluded.source,
                    match_kind = excluded.match_kind,
                    recorded_at = excluded.recorded_at
                """,
                rows,
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return len(rows)

    def fill_references(self) -> dict[str, dict[str, Any]]:
        """Return the recorded arrival reference prices (read-only, tolerant)."""
        try:
            rows = list(self._conn.execute("SELECT * FROM fill_references"))
        except sqlite3.OperationalError:
            # A ledger created before reference capture existed.
            return {}
        output: dict[str, dict[str, Any]] = {}
        for row in rows:
            price = _parse_decimal_text(row["reference_price"])
            if price is None or price <= _ZERO:
                continue
            output[row["activity_id"]] = {
                "reference_price": price,
                "source": row["source"],
                "match_kind": row["match_kind"],
                "recorded_at": row["recorded_at"],
            }
        return output

    def unreconciled_activities(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._replay()["unreconciled"])

    def summary(self) -> dict[str, Any]:
        replay = self._replay()
        return {
            "schema_version": SCHEMA_VERSION,
            "scope": self.scope.to_dict(),
            "opening": {
                "cash": Decimal(self._metadata["opening_cash"]),
                "start_at": datetime.fromisoformat(
                    self._metadata["start_at"].replace("Z", "+00:00")
                ).astimezone(timezone.utc),
                "empty_start_confirmed": self._metadata["empty_start_confirmed"] == "true",
            },
            "balances": replay["balances"],
            "positions": replay["positions"],
            "carry_ledger": tuple(replay["carry_rows"]),
            "unreconciled_activities": tuple(replay["unreconciled"]),
            "strategy_fingerprint": self._metadata.get("strategy_fingerprint") or None,
            "config_fingerprint": self._metadata.get("config_fingerprint") or None,
            "readonly": self._readonly,
        }

    # -- reconciliation -----------------------------------------------------

    def reconcile(
        self,
        broker_cash: Decimal | float | int | str | None,
        positions: Sequence[Any] | Mapping[str, Any] | None,
    ) -> ReconciliationReport:
        snapshot_at = datetime.now(timezone.utc)
        replay = self._replay()
        issues: list[str] = []
        cash_ok = broker_cash is not None
        cash_delta: Decimal | None = None
        if broker_cash is not None:
            try:
                broker_cash_value = _decimal(broker_cash, "broker_cash", required=True)
                assert broker_cash_value is not None
                cash_delta = broker_cash_value - replay["balances"]["cash"]
                if abs(cash_delta) > _EPS:
                    cash_ok = False
                    issues.append("cash_mismatch")
            except AccountingValidationError:
                cash_ok = False
                issues.append("broker_cash_invalid")
        else:
            issues.append("broker_cash_missing")

        positions_ok = positions is not None
        broker_positions: dict[str, Decimal] = {}
        position_deltas: dict[str, dict[str, Any]] = {}
        if positions is None:
            issues.append("broker_positions_missing")
        else:
            try:
                broker_positions = self._normalise_broker_positions(positions)
            except AccountingValidationError:
                positions_ok = False
                issues.append("broker_positions_invalid")
            else:
                symbols = set(broker_positions) | set(replay["positions"])
                for symbol in sorted(symbols):
                    ledger_qty = replay["positions"].get(symbol, {}).get("qty", _ZERO)
                    broker_qty = broker_positions.get(symbol, _ZERO)
                    delta = broker_qty - ledger_qty
                    ok = abs(delta) <= _EPS
                    position_deltas[symbol] = {
                        "broker_qty": broker_qty,
                        "ledger_qty": ledger_qty,
                        "delta": delta,
                        "ok": ok,
                    }
                    if not ok:
                        positions_ok = False
                        issues.append(f"position_mismatch:{symbol}")
        if positions is None or "broker_positions_invalid" in issues:
            position_deltas = {}

        unreconciled = tuple(replay["unreconciled"])
        if unreconciled:
            issues.append("unreconciled_activities")
        ok = bool(cash_ok and positions_ok and not unreconciled and not issues)
        return ReconciliationReport(
            ok=ok,
            cash_ok=bool(cash_ok),
            positions_ok=bool(positions_ok),
            cash_delta=cash_delta,
            position_deltas=position_deltas,
            unreconciled_activities=unreconciled,
            issues=tuple(dict.fromkeys(issues)),
            snapshot_at=snapshot_at,
            scope=self.scope,
        )

    @staticmethod
    def _normalise_broker_positions(
        positions: Sequence[Any] | Mapping[str, Any],
    ) -> dict[str, Decimal]:
        output: dict[str, Decimal] = {}
        if isinstance(positions, Mapping):
            items = positions.items()
            for symbol, value in items:
                raw_qty = value.get("qty") if isinstance(value, Mapping) else value
                qty = _decimal(raw_qty, f"broker position {symbol}", required=True)
                assert qty is not None
                output[canonical_symbol(symbol)] = qty
            return output

        for item in positions:
            if isinstance(item, Mapping):
                symbol = item.get("symbol") or item.get("asset_symbol")
                raw_qty = item.get("qty")
            else:
                symbol = getattr(item, "symbol", None)
                raw_qty = getattr(item, "qty", None)
            canonical = canonical_symbol(symbol)
            if not canonical:
                raise AccountingValidationError("broker position has no symbol.")
            qty = _decimal(raw_qty, f"broker position {canonical}", required=True)
            assert qty is not None
            output[canonical] = qty
        return output

    # -- snapshots / report -------------------------------------------------

    def snapshot(
        self,
        broker_cash: Decimal | float | int | str | None = None,
        broker_positions: Sequence[Any] | Mapping[str, Any] | None = None,
        captured_at: datetime | str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        if self._readonly:
            raise AccountingReadOnlyError("snapshot is unavailable on a read-only ledger.")
        if captured_at is None:
            captured = datetime.now(timezone.utc)
        else:
            captured, date_only = _parse_timestamp(captured_at, "captured_at")
            if date_only:
                raise AccountingValidationError("captured_at must be timezone-aware.")
        summary = self.summary()
        reconciliation = self.reconcile(broker_cash, broker_positions).to_dict()
        payload = {
            "snapshot_at": _datetime_text(captured),
            "scope_mode": self.scope.mode,
            "paper": self.scope.paper,
            "account_id": self.scope.account_id,
            "opening_cash": _decimal_text(summary["opening"]["cash"]),
            "opening_start_at": _datetime_text(summary["opening"]["start_at"]),
            "empty_start_confirmed": summary["opening"]["empty_start_confirmed"],
            "balances": summary["balances"],
            "positions": summary["positions"],
            # Separate carry rows (SPEC-W2-05 I3): dividends, cash interest and
            # realized sweep PnL are durable evidence, never folded into trading.
            "carry_ledger": summary["carry_ledger"],
            "reconciliation": reconciliation,
            "strategy_fingerprint": summary["strategy_fingerprint"],
            "config_fingerprint": summary["config_fingerprint"],
            "note": note,
        }
        encoded = _canonical_json(_jsonable(payload))
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = self._conn.execute(
                "INSERT INTO snapshots(captured_at, payload_json) VALUES(?, ?)",
                (_datetime_text(captured), encoded),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        result = dict(payload)
        result["snapshot_id"] = int(cursor.lastrowid)
        return _jsonable(result)

    def latest_snapshot(self) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT snapshot_id, payload_json FROM snapshots ORDER BY captured_at DESC, snapshot_id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        payload["snapshot_id"] = int(row["snapshot_id"])
        return payload

    def equity_history(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT snapshot_id, captured_at, payload_json FROM snapshots ORDER BY captured_at, snapshot_id"
        ).fetchall()
        history: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            balances = payload.get("balances", {})
            history.append(
                {
                    "snapshot_id": int(row["snapshot_id"]),
                    "snapshot_at": payload.get("snapshot_at", row["captured_at"]),
                    "cash": balances.get("cash"),
                    "equity_basis": balances.get("equity_basis"),
                    "realized_pnl": balances.get("realized_pnl"),
                    "unreconciled_count": balances.get("unreconciled_count", 0),
                }
            )
        return history

    def report(self) -> dict[str, Any]:
        summary = self.summary()
        return {
            "schema_version": summary["schema_version"],
            "scope": summary["scope"],
            "opening": {
                "cash": _decimal_text(summary["opening"]["cash"]),
                "start_at": _datetime_text(summary["opening"]["start_at"]),
                "empty_start_confirmed": summary["opening"]["empty_start_confirmed"],
            },
            "balances": _jsonable(summary["balances"]),
            "positions": _jsonable(summary["positions"]),
            "carry_ledger": _jsonable(summary["carry_ledger"]),
            "unreconciled_activities": _jsonable(summary["unreconciled_activities"]),
            "strategy_fingerprint": summary["strategy_fingerprint"],
            "config_fingerprint": summary["config_fingerprint"],
            "latest_snapshot": self.latest_snapshot(),
            "equity_history": self.equity_history(),
            "readonly": summary["readonly"],
        }
