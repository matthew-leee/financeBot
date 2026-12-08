"""Durable SQLite budget ledger for the Wave 4 hybrid LLM router.

``SPEC-W4-02`` / ``D-031``:

* Hard ``$0.50/day`` OpenRouter ceiling with conservative reservations.
* Exact provider billing (cache reads/writes, ``max(computed, provider_cost)``,
  never double-counting ``reasoning_tokens``).
* ``BEGIN IMMEDIATE`` serialization across threads and processes via SQLite
  WAL + ``busy_timeout``; every mutation is a single atomic transaction.
* AGY daily call caps counted per ``(day, role, provider="antigravity")``.
* Daily-cap overruns (``new_spent > effective_limit``) book the exact actual
  cost, clamp ``remaining_usd`` at zero, log ``[budget] OVERRUN`` and
  immediately persist ``HALT_INTEL``; sub-cap estimate drift
  (``actual > stored_reserved`` while ``new_spent <= effective_limit``)
  logs ``[budget] ESTIMATE_DRIFT`` and leaves the day ``NORMAL``.
* Corrupt / unreadable / unversioned databases fail closed and are never
  silently wiped or recreated.

All monetary values are ``Decimal`` and are stored as exact decimal text; no
``float`` ever enters or leaves the ledger.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator

from src.llm.models import (
    BudgetExceededError,
    ModelSpec,
    Provider,
    Role,
    Usage,
)
from src.llm.prompts import cache_savings_usd

logger = logging.getLogger(__name__)

LEDGER_SCHEMA_VERSION = 1
DAILY_LIMIT_USD = Decimal("2.00")
MAX_DAILY_LIMIT_USD = Decimal("50.00")
RESERVATION_SAFETY_MULTIPLIER = Decimal("2.50")
HALT_REFUSAL_THRESHOLD = 3

# -- SPEC-W7-05 offensive runtime budget profile ---------------------------
# Hard SQLite ceilings (``DAILY_LIMIT_USD`` above and System 1's $0.10/day
# ledger) are unchanged; the profile below is the default *runtime*
# allocation inside them: $0.10 System 2 (this ledger) + $0.05 System 1
# (System 1 ledger) = $0.15/day hard runtime default.
OFFENSIVE_SYSTEM2_DAILY_USD = Decimal("0.10")
OFFENSIVE_SYSTEM1_DAILY_USD = Decimal("0.05")
OFFENSIVE_RUNTIME_DAILY_USD = Decimal("0.15")
# Equity-scaled soft governor: min($0.12, 1.5% of equity / 365 per day).
SOFT_CAP_MAX_USD = Decimal("0.12")
SOFT_CAP_RATE = Decimal("0.015")
# Day-60 ROI demotion threshold (SPEC-W7-05).
ROI_DEMOTION_MIN_DAYS = 60
ROI_DEMOTION_COST_RATIO = Decimal("0.10")

_VALID_ROLES = (
    "digestor", "sentiment", "curator", "strategist",
    "pm_forecaster", "pm_rule_auditor",
)
_VALID_PROVIDERS = ("openrouter", "antigravity")
_CALL_STATUSES = ("reserved", "reconciled", "released", "failed")

_SCHEMA_COLUMNS: dict[str, tuple[str, ...]] = {
    "schema_meta": ("key", "value"),
    "budget_days": ("day", "limit_usd", "spent_usd", "reserved_usd", "updated_at"),
    "calls": (
        "call_id",
        "day",
        "role",
        "provider",
        "model_id",
        "reserved_usd",
        "max_cost_usd",
        "prompt_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "provider_cost_usd",
        "cost_usd",
        "savings_usd",
        "status",
        "reason",
        "created_at",
        "reconciled_at",
    ),
    "day_state": ("day", "mode", "budget_refusals", "last_reason", "updated_at"),
}

_SCHEMA_TABLE_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS budget_days (
        day TEXT PRIMARY KEY,
        limit_usd TEXT NOT NULL,
        spent_usd TEXT NOT NULL,
        reserved_usd TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calls (
        call_id TEXT PRIMARY KEY,
        day TEXT NOT NULL,
        role TEXT NOT NULL,
        provider TEXT NOT NULL,
        model_id TEXT NOT NULL,
        reserved_usd TEXT NOT NULL,
        max_cost_usd TEXT NOT NULL,
        prompt_tokens INTEGER,
        cached_tokens INTEGER,
        cache_write_tokens INTEGER,
        completion_tokens INTEGER,
        reasoning_tokens INTEGER,
        provider_cost_usd TEXT,
        cost_usd TEXT,
        savings_usd TEXT,
        status TEXT NOT NULL,
        reason TEXT,
        created_at TEXT NOT NULL,
        reconciled_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS day_state (
        day TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        budget_refusals INTEGER NOT NULL,
        last_reason TEXT,
        updated_at TEXT NOT NULL
    )
    """,
)

_SCHEMA_INDEX_SQL: tuple[str, ...] = (
    """
    CREATE INDEX IF NOT EXISTS idx_calls_day_role_provider_status
        ON calls(day, role, provider, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_calls_status_created
        ON calls(status, created_at)
    """,
)


class DegradationMode(str, Enum):
    """Operational intelligence state for one UTC day."""

    NORMAL = "normal"
    CACHED_ONLY = "cached_only"
    DETERMINISTIC = "deterministic"
    HALT_INTEL = "halt_intel"


class LedgerError(RuntimeError):
    """The budget ledger could not be opened or updated safely."""


class LedgerCorruptError(LedgerError):
    """The budget ledger is corrupt, unreadable, or from an unknown schema."""


class HaltIntelError(BudgetExceededError):
    """A reservation was refused because HALT_INTEL is active for its day."""

    def __init__(self, message: str, day: date | None = None) -> None:
        super().__init__(message)
        self.day = day


class ReservationRefusedError(BudgetExceededError):
    """A reservation was refused by budget/cap on a specific day."""

    def __init__(self, message: str, day: date | None = None) -> None:
        super().__init__(message)
        self.day = day


@dataclass(frozen=True)
class Reservation:
    """A durable pre-call budget reservation."""

    call_id: str
    day: date
    role: Role
    provider: Provider
    model_id: str
    reserved_usd: Decimal
    max_cost_usd: Decimal
    created_at: datetime


@dataclass(frozen=True)
class ReconciledCall:
    """The terminal accounting record for a reconciled call."""

    call_id: str
    day: date
    role: Role
    provider: Provider
    model_id: str
    reserved_usd: Decimal
    max_cost_usd: Decimal
    prompt_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    provider_cost_usd: Decimal | None
    cost_usd: Decimal
    savings_usd: Decimal
    status: str
    overrun: bool
    reconciled_at: datetime
    reason: str | None = None
    estimate_drift: bool = False


@dataclass(frozen=True)
class DayTotals:
    """Exact per-day budget totals with a clamped non-negative remainder."""

    day: date
    limit_usd: Decimal
    spent_usd: Decimal
    reserved_usd: Decimal
    remaining_usd: Decimal
    mode: DegradationMode
    call_count: int = 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Any, field_name: str = "clock") -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(
            f"{field_name} must return a datetime (got {type(value).__name__})"
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must return a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _to_text(value: Decimal) -> str:
    return format(value, "f")


_MIN_MONETARY_EXPONENT = -100
_MAX_MONETARY_EXPONENT = 10


def _require_sane_exponent(
    value: Decimal,
    field_name: str,
    exc_type: type[Exception],
) -> Decimal:
    """Reject absurd exponents at the ledger boundary (fail closed)."""
    adjusted = value.adjusted()
    if adjusted < _MIN_MONETARY_EXPONENT or adjusted > _MAX_MONETARY_EXPONENT:
        raise exc_type(
            f"{field_name} exponent is out of bounds "
            f"({_MIN_MONETARY_EXPONENT}..{_MAX_MONETARY_EXPONENT}, got {value!r})"
        )
    return value


def _exact_precision(a: Decimal, b: Decimal) -> int:
    """Enough significant digits for an exact ``a +/- b`` result."""
    a_tuple = a.as_tuple()
    b_tuple = b.as_tuple()
    a_hi = a_tuple.exponent + len(a_tuple.digits) - 1
    b_hi = b_tuple.exponent + len(b_tuple.digits) - 1
    hi = max(a_hi, b_hi)
    lo = min(a_tuple.exponent, b_tuple.exponent)
    return max(28, hi - lo + 4)


def _exact_add(a: Decimal, b: Decimal) -> Decimal:
    """Exact Decimal addition; never rounds to the ambient 28-digit context."""
    if not isinstance(a, Decimal) or not isinstance(b, Decimal):
        raise TypeError("exact arithmetic requires Decimal operands")
    if not a.is_finite() or not b.is_finite():
        raise ValueError("exact arithmetic requires finite Decimals")
    with localcontext() as ctx:
        ctx.prec = _exact_precision(a, b)
        return a + b


def _exact_sub(a: Decimal, b: Decimal) -> Decimal:
    """Exact Decimal subtraction; never rounds to the ambient 28-digit context."""
    if not isinstance(a, Decimal) or not isinstance(b, Decimal):
        raise TypeError("exact arithmetic requires Decimal operands")
    if not a.is_finite() or not b.is_finite():
        raise ValueError("exact arithmetic requires finite Decimals")
    with localcontext() as ctx:
        ctx.prec = _exact_precision(a, b)
        return a - b


def _exact_gt(a: Decimal, b: Decimal) -> bool:
    """Exact ``a > b`` via rational arithmetic (no Decimal context rounding)."""
    return Fraction(a) > Fraction(b)


def _exact_le(a: Decimal, b: Decimal) -> bool:
    """Exact ``a <= b`` via rational arithmetic (no Decimal context rounding)."""
    return Fraction(a) <= Fraction(b)


def _exact_lt(a: Decimal, b: Decimal) -> bool:
    """Exact ``a < b`` via rational arithmetic (no Decimal context rounding)."""
    return Fraction(a) < Fraction(b)


def _exact_eq(a: Decimal, b: Decimal) -> bool:
    """Exact Decimal equality (values compare exactly, unlike arithmetic)."""
    return a == b


def _monetary_precision(
    *values: Decimal,
    token_counts: tuple[int, ...] = (),
) -> int:
    """Generous precision for exact price * tokens accumulation."""
    digits = max((len(value.as_tuple().digits) for value in values), default=1)
    exponents = [value.as_tuple().exponent for value in values]
    span = max(exponents) - min(exponents) if exponents else 0
    token_digits = max(
        (len(str(abs(count))) for count in token_counts),
        default=1,
    )
    return max(28, digits + token_digits + span + 16)


def _from_text(value: Any, field_name: str) -> Decimal:
    if not isinstance(value, str):
        raise LedgerCorruptError(f"{field_name} must be stored as decimal text")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        raise LedgerCorruptError(f"{field_name} is not a valid Decimal: {value!r}") from None
    if not parsed.is_finite():
        raise LedgerCorruptError(f"{field_name} must be finite (got {value!r})")
    if parsed < 0:
        raise LedgerCorruptError(f"{field_name} must be >= 0 (got {value!r})")
    _require_sane_exponent(parsed, field_name, LedgerCorruptError)
    return parsed


def _require_day(value: Any) -> date:
    # ``datetime`` subclasses ``date``; reject it so a timestamp cannot
    # silently become a day key.
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"day must be a date (got {type(value).__name__})")
    return value


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _require_finite_decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(
            f"{field_name} must be Decimal (got {type(value).__name__})"
        )
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite (got {value!r})")
    _require_sane_exponent(value, field_name, ValueError)
    return value


def _parse_mode(value: Any) -> DegradationMode:
    if not isinstance(value, str):
        raise LedgerCorruptError("day_state.mode must be text")
    try:
        return DegradationMode(value)
    except ValueError:
        raise LedgerCorruptError(f"unknown day_state.mode: {value!r}") from None


def _from_limit_text(value: Any, field_name: str) -> Decimal:
    """Parse a stored day limit and enforce the hard ceiling."""
    limit = _from_text(value, field_name)
    if limit <= 0 or limit > MAX_DAILY_LIMIT_USD:
        raise LedgerCorruptError(
            f"{field_name} must be > 0 and <= {MAX_DAILY_LIMIT_USD} "
            f"(got {value!r})"
        )
    return limit


def _parse_day_row(row: Any) -> tuple[Decimal, Decimal, Decimal]:
    """Validate and parse ``(limit, spent, reserved)`` from ``budget_days``."""
    return (
        _from_limit_text(row[0], "budget_days.limit_usd"),
        _from_text(row[1], "budget_days.spent_usd"),
        _from_text(row[2], "budget_days.reserved_usd"),
    )


def _from_stored_int(
    value: Any,
    field_name: str,
    *,
    nullable: bool = False,
) -> int | None:
    if value is None:
        if nullable:
            return None
        raise LedgerCorruptError(f"{field_name} must be stored as an integer")
    if isinstance(value, bool) or not isinstance(value, int):
        raise LedgerCorruptError(
            f"{field_name} must be stored as an integer "
            f"(got {type(value).__name__})"
        )
    if value < 0:
        raise LedgerCorruptError(f"{field_name} must be >= 0 (got {value!r})")
    return value


def _parse_call_status(value: Any) -> str:
    if not isinstance(value, str) or value not in _CALL_STATUSES:
        raise LedgerCorruptError(f"calls.status is invalid: {value!r}")
    return value


def _parse_call_role(value: Any) -> str:
    if not isinstance(value, str) or value not in _VALID_ROLES:
        raise LedgerCorruptError(f"calls.role is invalid: {value!r}")
    return value


def _parse_call_provider(value: Any) -> str:
    if not isinstance(value, str) or value not in _VALID_PROVIDERS:
        raise LedgerCorruptError(f"calls.provider is invalid: {value!r}")
    return value


# ---------------------------------------------------------------------------
# Cost estimation and billing helpers (exact Decimal)
# ---------------------------------------------------------------------------


def estimate_max_cost_usd(
    messages: Sequence[Mapping[str, Any]],
    max_tokens: int,
    model: ModelSpec,
) -> Decimal:
    """Conservative upper bound for a single call (``D-031`` #3).

    ``estimated_prompt_tokens = ceil(utf8_bytes / 2) + 128`` and the whole
    estimate is multiplied by ``RESERVATION_SAFETY_MULTIPLIER``.  AGY calls
    are free on OpenRouter and therefore reserve exactly zero.
    """
    if not isinstance(model, ModelSpec):
        raise ValueError("model must be a ModelSpec")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
        raise ValueError("max_tokens must be an int")
    if max_tokens <= 0:
        raise ValueError("max_tokens must be > 0")
    if isinstance(messages, (str, bytes)) or not isinstance(messages, Sequence):
        raise ValueError("messages must be a sequence of mappings")
    canonical_messages = list(messages)
    for message in canonical_messages:
        if not isinstance(message, Mapping):
            raise ValueError("every message must be a mapping")
    if model.provider == "antigravity":
        return Decimal("0")
    try:
        canonical = json.dumps(
            canonical_messages,
            sort_keys=True,
            ensure_ascii=False,
        )
    except (TypeError, ValueError, RecursionError, UnicodeEncodeError) as exc:
        raise ValueError(f"messages are not canonically serializable: {exc}") from None
    estimated_prompt_tokens = (
        math.ceil(len(canonical.encode("utf-8")) / 2) + 128
    )
    with localcontext() as ctx:
        ctx.prec = _monetary_precision(
            model.price_in_per_m,
            model.price_out_per_m,
            token_counts=(estimated_prompt_tokens, max_tokens),
        )
        base = (
            Decimal(estimated_prompt_tokens) * model.price_in_per_m
            + Decimal(max_tokens) * model.price_out_per_m
        ) / Decimal("1000000")
        return base * RESERVATION_SAFETY_MULTIPLIER


def compute_actual_cost_usd(usage: Usage, model: ModelSpec) -> Decimal:
    """Exact billable cost for one call (``D-031`` #2).

    ``reasoning_tokens`` is a breakdown of ``completion_tokens`` on
    OpenRouter and is deliberately not added a second time.
    """
    if not isinstance(usage, Usage):
        raise ValueError(f"usage must be a Usage (got {type(usage).__name__})")
    if not isinstance(model, ModelSpec):
        raise ValueError("model must be a ModelSpec")
    if model.provider == "antigravity":
        return Decimal("0")
    uncached_in = usage.prompt_tokens - usage.cached_tokens
    if uncached_in < 0:  # Usage already enforces this; fail closed anyway.
        raise ValueError("cached_tokens exceeds prompt_tokens")
    if usage.provider_cost_usd is not None:
        _require_sane_exponent(
            usage.provider_cost_usd,
            "usage.provider_cost_usd",
            ValueError,
        )
    with localcontext() as ctx:
        ctx.prec = _monetary_precision(
            model.price_in_per_m,
            model.price_cache_read_per_m,
            model.price_cache_write_per_m,
            model.price_out_per_m,
            token_counts=(
                uncached_in,
                usage.cached_tokens,
                usage.cache_write_tokens,
                usage.completion_tokens,
            ),
        )
        computed = (
            Decimal(uncached_in) * model.price_in_per_m
            + Decimal(usage.cached_tokens) * model.price_cache_read_per_m
            + Decimal(usage.cache_write_tokens) * model.price_cache_write_per_m
            + Decimal(usage.completion_tokens) * model.price_out_per_m
        ) / Decimal("1000000")
    if usage.provider_cost_usd is not None and _exact_gt(
        usage.provider_cost_usd, computed
    ):
        return usage.provider_cost_usd
    return computed


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class BudgetLedger:
    """Durable, process/thread-safe SQLite budget ledger."""

    def __init__(
        self,
        path: str | Path,
        *,
        daily_limit_usd: Decimal = DAILY_LIMIT_USD,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        limit = _require_finite_decimal(daily_limit_usd, "daily_limit_usd")
        if limit <= 0:
            raise ValueError("daily_limit_usd must be > 0")
        if limit > MAX_DAILY_LIMIT_USD:
            raise ValueError(
                "daily_limit_usd must not exceed the hard $50.00/day ceiling"
            )
        if not isinstance(path, (str, Path)):
            raise ValueError("path must be a str or Path")
        raw_path = os.fspath(path)
        if not isinstance(raw_path, str):
            raise ValueError("path must resolve to a string path")
        cleaned = raw_path.strip()
        if not cleaned or cleaned == ".":
            raise ValueError("path must be a non-empty durable file path")
        if cleaned == ":memory:":
            raise ValueError(
                "path must be a durable file path; ':memory:' is not allowed"
            )
        lowered = cleaned.lower()
        if lowered.startswith("file:") and "mode=memory" in lowered:
            raise ValueError("in-memory SQLite URIs are not allowed")
        if clock is not None and not callable(clock):
            raise ValueError("clock must be callable")
        self._path = raw_path
        self._daily_limit_usd = limit
        self._clock: Callable[[], datetime] = clock or _utc_now
        _as_utc(self._clock())
        self._initialize()

    # -- connection / transaction plumbing --------------------------------
    @property
    def path(self) -> str:
        return self._path

    @property
    def daily_limit_usd(self) -> Decimal:
        return self._daily_limit_usd

    def current_day(self) -> date:
        """Authoritative UTC day derived from the ledger clock right now."""
        return self._now().date()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._path,
            isolation_level=None,
            timeout=15.0,
        )
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _db_error(exc: sqlite3.Error) -> LedgerError:
        message = str(exc).lower()
        if any(
            marker in message
            for marker in (
                "not a database",
                "malformed",
                "corrupt",
                "disk i/o",
                "encrypted",
                "no such table",
                "no such column",
                "has no column named",
            )
        ):
            return LedgerCorruptError(f"budget ledger is corrupt/unreadable: {exc}")
        return LedgerError(f"budget ledger SQLite failure: {exc}")

    @classmethod
    def _verify_runtime_schema(cls, conn: sqlite3.Connection) -> None:
        """Fail closed if the durable schema vanished under an open ledger."""
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        names = {str(row[0]) for row in rows}
        missing = sorted(set(_SCHEMA_COLUMNS) - names)
        if missing:
            raise LedgerCorruptError(
                "budget ledger schema disappeared at runtime; missing table(s) "
                f"{missing!r}"
            )
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        if row is None or row[0] != str(LEDGER_SCHEMA_VERSION):
            raise LedgerCorruptError(
                "budget ledger schema_version disappeared or changed at runtime"
            )
        for table, expected_columns in _SCHEMA_COLUMNS.items():
            cls._validate_table_columns(conn, table, expected_columns)

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """One ``BEGIN IMMEDIATE`` transaction, committed or rolled back."""
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            self._verify_runtime_schema(conn)
            yield conn
            conn.execute("COMMIT")
        except (BudgetExceededError, ValueError, LedgerError):
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise self._db_error(exc) from None
        except BaseException:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            if conn is not None:
                conn.close()

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        """A consistent read snapshot (WAL readers never block writers)."""
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            conn.execute("BEGIN")
            self._verify_runtime_schema(conn)
            yield conn
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise self._db_error(exc) from None
        except BaseException:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            if conn is not None:
                conn.close()

    # -- schema ------------------------------------------------------------
    def _initialize(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            try:
                preexisting_nonempty = os.path.getsize(self._path) > 0
            except OSError:
                preexisting_nonempty = False
            conn = self._connect()
            current_mode_row = conn.execute("PRAGMA journal_mode").fetchone()
            current_mode = (
                str(current_mode_row[0]).lower()
                if current_mode_row is not None
                else ""
            )
            if current_mode != "wal":
                mode_row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if mode_row is None or str(mode_row[0]).lower() != "wal":
                    raise LedgerError("budget ledger could not enable SQLite WAL mode")
            check_row = conn.execute("PRAGMA quick_check").fetchone()
            if check_row is None or str(check_row[0]).lower() != "ok":
                raise LedgerCorruptError(
                    "budget ledger failed SQLite quick_check integrity validation"
                )
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._create_or_validate_schema(
                    conn,
                    preexisting_nonempty=preexisting_nonempty,
                )
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            conn.execute("COMMIT")
        except (LedgerError, ValueError):
            raise
        except sqlite3.Error as exc:
            raise self._db_error(exc) from None
        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _validate_table_columns(
        conn: sqlite3.Connection,
        table: str,
        expected_columns: tuple[str, ...],
    ) -> None:
        info = conn.execute(f"PRAGMA table_info({table})").fetchall()
        actual_columns = tuple(str(row[1]) for row in info)
        if actual_columns != expected_columns:
            raise LedgerCorruptError(
                f"budget ledger table {table!r} has unexpected columns: "
                f"{actual_columns!r}"
            )

    @staticmethod
    def _create_or_validate_schema(
        conn: sqlite3.Connection,
        *,
        preexisting_nonempty: bool,
    ) -> None:
        existing_rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        existing = {str(row[0]) for row in existing_rows}
        expected = set(_SCHEMA_COLUMNS)
        schema_version_row = conn.execute("PRAGMA schema_version").fetchone()
        schema_version = (
            int(schema_version_row[0])
            if schema_version_row is not None
            and isinstance(schema_version_row[0], int)
            else 0
        )

        if not existing:
            if preexisting_nonempty or schema_version > 0:
                raise LedgerCorruptError(
                    "budget ledger file is non-empty or its schema was dropped "
                    "(schema_version="
                    f"{schema_version}); refusing to silently rebuild an "
                    "emptied database"
                )
            # Only a genuinely brand-new database may have tables created.
            for statement in _SCHEMA_TABLE_SQL:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?)",
                (str(LEDGER_SCHEMA_VERSION),),
            )
        else:
            # Never recreate a missing table: a partially dropped schema is
            # corruption, not an invitation to silently rebuild it.
            missing = sorted(expected - existing)
            if missing:
                raise LedgerCorruptError(
                    "budget ledger is missing required table(s) "
                    f"{missing!r}; refusing to recreate a tampered schema"
                )
            unexpected = sorted(existing - expected)
            if unexpected:
                raise LedgerCorruptError(
                    "budget ledger contains unexpected table(s) "
                    f"{unexpected!r}; refusing to touch an unknown schema"
                )

        for table, expected_columns in _SCHEMA_COLUMNS.items():
            BudgetLedger._validate_table_columns(conn, table, expected_columns)

        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            raise LedgerCorruptError(
                "budget ledger has schema_meta but no schema_version; refusing "
                "to guess its schema"
            )
        if not isinstance(row[0], str) or row[0] != str(LEDGER_SCHEMA_VERSION):
            raise LedgerCorruptError(
                "budget ledger schema version mismatch: "
                f"found {row[0]!r}, expected {LEDGER_SCHEMA_VERSION!r}"
            )

        for statement in _SCHEMA_INDEX_SQL:
            conn.execute(statement)

    # -- internal read helpers --------------------------------------------
    @staticmethod
    def _ensure_day_row(
        conn: sqlite3.Connection,
        day: date,
        *,
        limit_usd: Decimal,
        now: datetime,
    ) -> tuple[Decimal, Decimal, Decimal]:
        conn.execute(
            """
            INSERT INTO budget_days(day, limit_usd, spent_usd, reserved_usd, updated_at)
            VALUES (?, ?, '0', '0', ?)
            ON CONFLICT(day) DO NOTHING
            """,
            (day.isoformat(), _to_text(limit_usd), now.isoformat()),
        )
        row = conn.execute(
            "SELECT limit_usd, spent_usd, reserved_usd FROM budget_days WHERE day=?",
            (day.isoformat(),),
        ).fetchone()
        if row is None:
            raise LedgerError(f"failed to create budget_days row for {day.isoformat()}")
        return _parse_day_row(row)

    @staticmethod
    def _audit_day_accounting(
        conn: sqlite3.Connection,
        day: date,
        *,
        spent_usd: Decimal,
        reserved_usd: Decimal,
    ) -> None:
        """Cross-check ``budget_days`` against every durable ``calls`` row."""
        rows = conn.execute(
            """
            SELECT call_id, role, provider, status, reserved_usd, cost_usd
            FROM calls WHERE day=?
            """,
            (day.isoformat(),),
        ).fetchall()
        sum_reserved = Decimal("0")
        sum_cost = Decimal("0")
        for call_id, role, provider, status, reserved_text, cost_text in rows:
            label = str(call_id)
            _parse_call_role(role)
            status = _parse_call_status(status)
            provider = _parse_call_provider(provider)
            call_reserved = _from_text(
                reserved_text, f"calls[{label}].reserved_usd"
            )
            call_cost = (
                None
                if cost_text is None
                else _from_text(cost_text, f"calls[{label}].cost_usd")
            )
            if provider == "antigravity":
                if not _exact_eq(call_reserved, Decimal("0")):
                    raise LedgerCorruptError(
                        f"antigravity call {label!r} must reserve exactly zero"
                    )
                if call_cost is not None and not _exact_eq(
                    call_cost, Decimal("0")
                ):
                    raise LedgerCorruptError(
                        f"antigravity call {label!r} must cost exactly zero"
                    )
            if status == "reserved":
                if call_cost is not None:
                    raise LedgerCorruptError(
                        f"reserved call {label!r} must not carry a booked cost"
                    )
                if provider == "openrouter":
                    sum_reserved = _exact_add(sum_reserved, call_reserved)
            elif status == "reconciled":
                if call_cost is None:
                    raise LedgerCorruptError(
                        f"reconciled call {label!r} is missing cost_usd"
                    )
                if provider == "openrouter":
                    sum_cost = _exact_add(sum_cost, call_cost)
            else:
                if call_cost is not None:
                    raise LedgerCorruptError(
                        f"{status!r} call {label!r} must not carry a booked cost"
                    )
        if not _exact_eq(spent_usd, sum_cost):
            raise LedgerCorruptError(
                "budget_days.spent_usd disagrees with reconciled calls: "
                f"stored={spent_usd!r} calls_sum={sum_cost!r}"
            )
        if not _exact_eq(reserved_usd, sum_reserved):
            raise LedgerCorruptError(
                "budget_days.reserved_usd disagrees with reserved calls: "
                f"stored={reserved_usd!r} calls_sum={sum_reserved!r}"
            )

    @staticmethod
    def _read_mode(conn: sqlite3.Connection, day: date) -> DegradationMode:
        row = conn.execute(
            "SELECT mode, budget_refusals FROM day_state WHERE day=?",
            (day.isoformat(),),
        ).fetchone()
        if row is None:
            return DegradationMode.NORMAL
        mode = _parse_mode(row[0])
        _from_stored_int(row[1], "day_state.budget_refusals")
        return mode

    @staticmethod
    def _upsert_mode(
        conn: sqlite3.Connection,
        day: date,
        mode: DegradationMode,
        *,
        reason: str | None,
        now: datetime,
        budget_refusals: int | None = None,
    ) -> None:
        if not isinstance(mode, DegradationMode):
            raise ValueError("mode must be a DegradationMode")
        if budget_refusals is not None:
            if isinstance(budget_refusals, bool) or not isinstance(
                budget_refusals, int
            ):
                raise ValueError("budget_refusals must be an int or None")
            if budget_refusals < 0:
                raise ValueError("budget_refusals must be >= 0")
        if budget_refusals is None:
            conn.execute(
                """
                INSERT INTO day_state(day, mode, budget_refusals, last_reason, updated_at)
                VALUES (?, ?, 0, ?, ?)
                ON CONFLICT(day) DO UPDATE SET
                    mode=excluded.mode,
                    last_reason=excluded.last_reason,
                    updated_at=excluded.updated_at
                """,
                (day.isoformat(), mode.value, reason, now.isoformat()),
            )
            return
        conn.execute(
            """
            INSERT INTO day_state(day, mode, budget_refusals, last_reason, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(day) DO UPDATE SET
                mode=excluded.mode,
                budget_refusals=excluded.budget_refusals,
                last_reason=excluded.last_reason,
                updated_at=excluded.updated_at
            """,
            (day.isoformat(), mode.value, budget_refusals, reason, now.isoformat()),
        )

    def _now(self) -> datetime:
        return _as_utc(self._clock())

    # -- reservations ------------------------------------------------------
    def reserve(
        self,
        *,
        call_id: str,
        role: str,
        model_id: str,
        max_cost_usd: Decimal,
        provider: Provider = "openrouter",
        daily_call_cap: int | None = None,
        day: date | None = None,
    ) -> Reservation:
        """Atomically reserve budget (OpenRouter) or an AGY call slot."""
        call_id = _require_non_empty_str(call_id, "call_id")
        role = _require_non_empty_str(role, "role")
        if role not in _VALID_ROLES:
            raise ValueError(f"role must be one of {_VALID_ROLES}")
        model_id = _require_non_empty_str(model_id, "model_id")
        if provider not in _VALID_PROVIDERS:
            raise ValueError(f"provider must be one of {_VALID_PROVIDERS}")
        max_cost = _require_finite_decimal(max_cost_usd, "max_cost_usd")
        if max_cost < 0:
            raise ValueError("max_cost_usd must be >= 0")
        if provider == "antigravity" and max_cost != 0:
            raise ValueError("antigravity calls must reserve exactly Decimal('0')")
        if daily_call_cap is not None:
            if isinstance(daily_call_cap, bool) or not isinstance(daily_call_cap, int):
                raise ValueError("daily_call_cap must be an int or None")
            if daily_call_cap <= 0:
                raise ValueError("daily_call_cap must be > 0")
        explicit_day = _require_day(day) if day is not None else None

        with self._write_tx() as conn:
            now = self._now()
            reservation_day = explicit_day if explicit_day is not None else now.date()
            limit, spent, reserved = self._ensure_day_row(
                conn,
                reservation_day,
                limit_usd=self._daily_limit_usd,
                now=now,
            )
            self._audit_day_accounting(
                conn,
                reservation_day,
                spent_usd=spent,
                reserved_usd=reserved,
            )
            mode = self._read_mode(conn, reservation_day)
            if mode is DegradationMode.HALT_INTEL:
                raise HaltIntelError(
                    f"[budget] HALT_INTEL active for {reservation_day.isoformat()}; "
                    "no further intelligence calls are permitted today",
                    reservation_day,
                )
            duplicate = conn.execute(
                "SELECT 1 FROM calls WHERE call_id=?",
                (call_id,),
            ).fetchone()
            if duplicate is not None:
                raise ValueError(f"duplicate call_id: {call_id!r}")
            if provider == "antigravity" and daily_call_cap is not None:
                cap_row = conn.execute(
                    """
                    SELECT COUNT(*) FROM calls
                    WHERE day=? AND role=? AND provider='antigravity'
                      AND status IN ('reserved', 'reconciled')
                    """,
                    (reservation_day.isoformat(), role),
                ).fetchone()
                count = int(cap_row[0]) if cap_row is not None else 0
                if count >= daily_call_cap:
                    raise ReservationRefusedError(
                        "[budget] AGY daily call cap reached: "
                        f"role={role} day={reservation_day.isoformat()} "
                        f"count={count} cap={daily_call_cap}",
                        reservation_day,
                    )
            if provider == "openrouter":
                effective_limit = min(limit, self._daily_limit_usd)
                projected = _exact_add(
                    _exact_add(spent, reserved),
                    max_cost,
                )
                if not _exact_le(projected, effective_limit):
                    raise ReservationRefusedError(
                        "[budget] insufficient OpenRouter budget: "
                        f"day={reservation_day.isoformat()} "
                        f"spent_usd={_to_text(spent)} "
                        f"reserved_usd={_to_text(reserved)} "
                        f"max_cost_usd={_to_text(max_cost)} "
                        f"limit_usd={_to_text(effective_limit)} "
                        f"stored_limit_usd={_to_text(limit)}",
                        reservation_day,
                    )
            conn.execute(
                """
                UPDATE budget_days
                SET reserved_usd=?, updated_at=?
                WHERE day=?
                """,
                (
                    _to_text(_exact_add(reserved, max_cost)),
                    now.isoformat(),
                    reservation_day.isoformat(),
                ),
            )
            conn.execute(
                """
                INSERT INTO calls(
                    call_id, day, role, provider, model_id, reserved_usd,
                    max_cost_usd, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved', ?)
                """,
                (
                    call_id,
                    reservation_day.isoformat(),
                    role,
                    provider,
                    model_id,
                    _to_text(max_cost),
                    _to_text(max_cost),
                    now.isoformat(),
                ),
            )
        return Reservation(
            call_id=call_id,
            day=reservation_day,
            role=role,  # type: ignore[arg-type]
            provider=provider,
            model_id=model_id,
            reserved_usd=max_cost,
            max_cost_usd=max_cost,
            created_at=now,
        )

    # -- reconciliation / release -----------------------------------------
    def reconcile(
        self,
        reservation: Reservation,
        *,
        usage: Usage,
        model: ModelSpec,
    ) -> ReconciledCall:
        """Book the exact actual cost for a reserved call in one transaction."""
        if not isinstance(reservation, Reservation):
            raise ValueError("reservation must be a Reservation")
        if not isinstance(usage, Usage):
            raise ValueError("usage must be a Usage")
        if not isinstance(model, ModelSpec):
            raise ValueError("model must be a ModelSpec")
        if model.model_id != reservation.model_id:
            raise ValueError(
                f"model.model_id {model.model_id!r} does not match reservation "
                f"{reservation.model_id!r}"
            )
        if model.provider != reservation.provider:
            raise ValueError(
                f"model.provider {model.provider!r} does not match reservation "
                f"{reservation.provider!r}"
            )
        actual = compute_actual_cost_usd(usage, model)
        with localcontext() as ctx:
            ctx.prec = _monetary_precision(
                model.price_in_per_m,
                model.price_cache_read_per_m,
                token_counts=(usage.cached_tokens,),
            )
            savings = cache_savings_usd(usage, model)
        now = self._now()

        with self._write_tx() as conn:
            row = conn.execute(
                """
                SELECT day, role, provider, model_id, reserved_usd, status
                FROM calls WHERE call_id=?
                """,
                (reservation.call_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown reservation: {reservation.call_id!r}")
            stored_day, stored_role, stored_provider, stored_model, stored_reserved_text, status = row
            status = _parse_call_status(status)
            if status != "reserved":
                raise ValueError(
                    f"call {reservation.call_id!r} is {status!r}, not 'reserved'; "
                    "double reconcile/release is refused"
                )
            if stored_day != reservation.day.isoformat():
                raise ValueError(
                    f"reservation day {reservation.day.isoformat()!r} does not "
                    f"match stored day {stored_day!r}"
                )
            if (
                stored_role != reservation.role
                or stored_provider != reservation.provider
                or stored_model != reservation.model_id
            ):
                raise ValueError(
                    f"reservation identity does not match stored call "
                    f"{reservation.call_id!r}"
                )
            stored_reserved = _from_text(stored_reserved_text, "calls.reserved_usd")
            if stored_reserved != reservation.reserved_usd:
                raise LedgerError(
                    f"reservation reserved_usd {reservation.reserved_usd!r} does "
                    f"not match stored {stored_reserved!r}"
                )
            limit, spent, reserved = self._ensure_day_row(
                conn,
                reservation.day,
                limit_usd=self._daily_limit_usd,
                now=now,
            )
            self._audit_day_accounting(
                conn,
                reservation.day,
                spent_usd=spent,
                reserved_usd=reserved,
            )
            effective_limit = min(limit, self._daily_limit_usd)
            new_reserved = _exact_sub(reserved, stored_reserved)
            if _exact_lt(new_reserved, Decimal("0")):
                raise LedgerError(
                    "ledger invariant violated: reserved_usd would become negative"
                )
            new_spent = _exact_add(spent, actual)
            estimate_drift = _exact_gt(actual, stored_reserved)
            overrun = _exact_gt(new_spent, effective_limit)
            conn.execute(
                """
                UPDATE calls SET
                    prompt_tokens=?,
                    cached_tokens=?,
                    cache_write_tokens=?,
                    completion_tokens=?,
                    reasoning_tokens=?,
                    provider_cost_usd=?,
                    cost_usd=?,
                    savings_usd=?,
                    status='reconciled',
                    reconciled_at=?
                WHERE call_id=?
                """,
                (
                    usage.prompt_tokens,
                    usage.cached_tokens,
                    usage.cache_write_tokens,
                    usage.completion_tokens,
                    usage.reasoning_tokens,
                    (
                        _to_text(usage.provider_cost_usd)
                        if usage.provider_cost_usd is not None
                        else None
                    ),
                    _to_text(actual),
                    _to_text(savings),
                    now.isoformat(),
                    reservation.call_id,
                ),
            )
            conn.execute(
                """
                UPDATE budget_days SET
                    spent_usd=?,
                    reserved_usd=?,
                    updated_at=?
                WHERE day=?
                """,
                (
                    _to_text(new_spent),
                    _to_text(new_reserved),
                    now.isoformat(),
                    reservation.day.isoformat(),
                ),
            )
            if overrun:
                self._upsert_mode(
                    conn,
                    reservation.day,
                    DegradationMode.HALT_INTEL,
                    reason=(
                        "budget_overrun: "
                        f"actual_usd={_to_text(actual)} "
                        f"reserved_usd={_to_text(stored_reserved)} "
                        f"spent_usd={_to_text(new_spent)} "
                        f"limit_usd={_to_text(effective_limit)} "
                        f"stored_limit_usd={_to_text(limit)}"
                    ),
                    now=now,
                )

        if overrun:
            true_remaining = _exact_sub(
                _exact_sub(effective_limit, new_spent),
                new_reserved,
            )
            if _exact_lt(true_remaining, Decimal("0")):
                true_remaining = Decimal("0")
            logger.error(
                "[budget] OVERRUN day=%s model=%s actual_usd=%s reserved_usd=%s "
                "spent_usd=%s limit_usd=%s remaining_usd=%s",
                reservation.day.isoformat(),
                reservation.model_id,
                _to_text(actual),
                _to_text(stored_reserved),
                _to_text(new_spent),
                _to_text(limit),
                _to_text(true_remaining),
            )
        elif estimate_drift:
            true_remaining = _exact_sub(
                _exact_sub(effective_limit, new_spent),
                new_reserved,
            )
            if _exact_lt(true_remaining, Decimal("0")):
                true_remaining = Decimal("0")
            logger.warning(
                "[budget] ESTIMATE_DRIFT day=%s model=%s actual_usd=%s "
                "reserved_usd=%s spent_usd=%s limit_usd=%s remaining_usd=%s",
                reservation.day.isoformat(),
                reservation.model_id,
                _to_text(actual),
                _to_text(stored_reserved),
                _to_text(new_spent),
                _to_text(effective_limit),
                _to_text(true_remaining),
            )
        return ReconciledCall(
            call_id=reservation.call_id,
            day=reservation.day,
            role=reservation.role,
            provider=reservation.provider,
            model_id=reservation.model_id,
            reserved_usd=stored_reserved,
            max_cost_usd=reservation.max_cost_usd,
            prompt_tokens=usage.prompt_tokens,
            cached_tokens=usage.cached_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            completion_tokens=usage.completion_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            provider_cost_usd=usage.provider_cost_usd,
            cost_usd=actual,
            savings_usd=savings,
            status="reconciled",
            overrun=overrun,
            reconciled_at=now,
            reason=None,
            estimate_drift=estimate_drift,
        )

    def release(self, reservation: Reservation, *, reason: str) -> None:
        """Release a still-reserved call and return its budget atomically."""
        if not isinstance(reservation, Reservation):
            raise ValueError("reservation must be a Reservation")
        reason = _require_non_empty_str(reason, "reason")
        now = self._now()
        with self._write_tx() as conn:
            row = conn.execute(
                """
                SELECT day, role, provider, model_id, reserved_usd, status
                FROM calls WHERE call_id=?
                """,
                (reservation.call_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown reservation: {reservation.call_id!r}")
            (
                stored_day,
                stored_role,
                stored_provider,
                stored_model,
                stored_reserved_text,
                status,
            ) = row
            status = _parse_call_status(status)
            if status != "reserved":
                raise ValueError(
                    f"call {reservation.call_id!r} is {status!r}, not 'reserved'; "
                    "double release/reconcile is refused"
                )
            if stored_day != reservation.day.isoformat():
                raise ValueError(
                    f"reservation day {reservation.day.isoformat()!r} does not "
                    f"match stored day {stored_day!r}"
                )
            if (
                stored_role != reservation.role
                or stored_provider != reservation.provider
                or stored_model != reservation.model_id
            ):
                raise ValueError(
                    f"reservation identity does not match stored call "
                    f"{reservation.call_id!r}"
                )
            stored_reserved = _from_text(stored_reserved_text, "calls.reserved_usd")
            if stored_reserved != reservation.reserved_usd:
                raise LedgerError(
                    f"reservation reserved_usd {reservation.reserved_usd!r} does "
                    f"not match stored {stored_reserved!r}"
                )
            _limit, _spent, reserved = self._ensure_day_row(
                conn,
                reservation.day,
                limit_usd=self._daily_limit_usd,
                now=now,
            )
            self._audit_day_accounting(
                conn,
                reservation.day,
                spent_usd=_spent,
                reserved_usd=reserved,
            )
            new_reserved = _exact_sub(reserved, stored_reserved)
            if _exact_lt(new_reserved, Decimal("0")):
                raise LedgerError(
                    "ledger invariant violated: reserved_usd would become negative"
                )
            conn.execute(
                """
                UPDATE calls SET status='released', reason=?
                WHERE call_id=?
                """,
                (reason, reservation.call_id),
            )
            conn.execute(
                """
                UPDATE budget_days SET reserved_usd=?, updated_at=?
                WHERE day=?
                """,
                (
                    _to_text(new_reserved),
                    now.isoformat(),
                    reservation.day.isoformat(),
                ),
            )

    def expire_orphans(
        self,
        *,
        older_than: timedelta,
        now: datetime | None = None,
    ) -> int:
        """Release reserved calls older than ``older_than``; return the count."""
        if not isinstance(older_than, timedelta):
            raise ValueError("older_than must be a timedelta")
        if older_than < timedelta(0):
            raise ValueError("older_than must be >= 0")
        current = self._now() if now is None else _as_utc(now, "now")
        cutoff = current - older_than

        expired = 0
        with self._write_tx() as conn:
            rows = conn.execute(
                """
                SELECT call_id, day, reserved_usd, created_at
                FROM calls WHERE status='reserved'
                """
            ).fetchall()
            for call_id, day_text, reserved_text, created_text in rows:
                if not isinstance(created_text, str):
                    raise LedgerCorruptError("calls.created_at must be TEXT")
                try:
                    created_at = datetime.fromisoformat(created_text)
                except ValueError:
                    raise LedgerCorruptError(
                        f"calls.created_at is not ISO-8601: {created_text!r}"
                    ) from None
                if created_at.tzinfo is None or created_at.utcoffset() is None:
                    raise LedgerCorruptError(
                        f"calls.created_at is not timezone-aware: {created_text!r}"
                    )
                if created_at.astimezone(timezone.utc) >= cutoff:
                    continue
                if not isinstance(day_text, str):
                    raise LedgerCorruptError("calls.day must be TEXT")
                try:
                    day_value = date.fromisoformat(day_text)
                except ValueError:
                    raise LedgerCorruptError(
                        f"calls.day is not ISO-8601: {day_text!r}"
                    ) from None
                stored_reserved = _from_text(
                    reserved_text, "calls.reserved_usd"
                )
                _limit, _spent, reserved = self._ensure_day_row(
                    conn,
                    day_value,
                    limit_usd=self._daily_limit_usd,
                    now=current,
                )
                self._audit_day_accounting(
                    conn,
                    day_value,
                    spent_usd=_spent,
                    reserved_usd=reserved,
                )
                new_reserved = _exact_sub(reserved, stored_reserved)
                if _exact_lt(new_reserved, Decimal("0")):
                    raise LedgerError(
                        "ledger invariant violated: reserved_usd would become "
                        "negative during orphan expiry"
                    )
                conn.execute(
                    """
                    UPDATE calls SET status='released', reason='orphan_expired'
                    WHERE call_id=?
                    """,
                    (call_id,),
                )
                conn.execute(
                    """
                    UPDATE budget_days SET reserved_usd=?, updated_at=?
                    WHERE day=?
                    """,
                    (
                        _to_text(new_reserved),
                        current.isoformat(),
                        day_value.isoformat(),
                    ),
                )
                expired += 1
        return expired

    # -- reads -------------------------------------------------------------
    def day_totals(self, day: date) -> DayTotals:
        """Exact totals for ``day`` with ``remaining_usd`` clamped at zero."""
        day = _require_day(day)
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT limit_usd, spent_usd, reserved_usd
                FROM budget_days WHERE day=?
                """,
                (day.isoformat(),),
            ).fetchone()
            if row is None:
                limit = self._daily_limit_usd
                spent = Decimal("0")
                reserved = Decimal("0")
            else:
                limit, spent, reserved = _parse_day_row(row)
            self._audit_day_accounting(
                conn,
                day,
                spent_usd=spent,
                reserved_usd=reserved,
            )
            mode = self._read_mode(conn, day)
            count_row = conn.execute(
                "SELECT COUNT(*) FROM calls WHERE day=?",
                (day.isoformat(),),
            ).fetchone()
            call_count = int(count_row[0]) if count_row is not None else 0
        effective_limit = min(limit, self._daily_limit_usd)
        remaining = _exact_sub(
            _exact_sub(effective_limit, spent),
            reserved,
        )
        if _exact_lt(remaining, Decimal("0")):
            remaining = Decimal("0")
        return DayTotals(
            day=day,
            limit_usd=limit,
            spent_usd=spent,
            reserved_usd=reserved,
            remaining_usd=remaining,
            mode=mode,
            call_count=call_count,
        )

    def get_mode(self, day: date) -> DegradationMode:
        """Return the persisted mode for ``day`` (``NORMAL`` when absent)."""
        day = _require_day(day)
        with self._read_conn() as conn:
            return self._read_mode(conn, day)

    def record_budget_refusal(
        self,
        day: date,
        *,
        role: str,
        reason: str,
    ) -> DegradationMode:
        """Increment the refusal counter and HALT after the third refusal."""
        day = _require_day(day)
        role = _require_non_empty_str(role, "role")
        if role not in _VALID_ROLES:
            raise ValueError(f"role must be one of {_VALID_ROLES}")
        reason = _require_non_empty_str(reason, "reason")
        now = self._now()
        with self._write_tx() as conn:
            self._ensure_day_row(
                conn,
                day,
                limit_usd=self._daily_limit_usd,
                now=now,
            )
            row = conn.execute(
                "SELECT mode, budget_refusals FROM day_state WHERE day=?",
                (day.isoformat(),),
            ).fetchone()
            if row is None:
                current_mode = DegradationMode.NORMAL
                refusals = 0
            else:
                current_mode = _parse_mode(row[0])
                refusals = _from_stored_int(
                    row[1], "day_state.budget_refusals"
                )
            refusals += 1
            if current_mode is DegradationMode.HALT_INTEL:
                new_mode = DegradationMode.HALT_INTEL
            elif refusals >= HALT_REFUSAL_THRESHOLD:
                new_mode = DegradationMode.HALT_INTEL
            else:
                new_mode = current_mode
            self._upsert_mode(
                conn,
                day,
                new_mode,
                reason=reason,
                now=now,
                budget_refusals=refusals,
            )
        if new_mode is DegradationMode.HALT_INTEL:
            logger.error(
                "[budget] HALT_INTEL day=%s refusals=%s threshold=%s role=%s "
                "reason=%s",
                day.isoformat(),
                refusals,
                HALT_REFUSAL_THRESHOLD,
                role,
                reason,
            )
        return new_mode

    def daily_report(self, day: date) -> dict[str, Any]:
        """Auditable daily report: spend, remaining, calls, cache, savings."""
        day = _require_day(day)
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT limit_usd, spent_usd, reserved_usd
                FROM budget_days WHERE day=?
                """,
                (day.isoformat(),),
            ).fetchone()
            if row is None:
                limit = self._daily_limit_usd
                spent = Decimal("0")
                reserved = Decimal("0")
            else:
                limit, spent, reserved = _parse_day_row(row)
            self._audit_day_accounting(
                conn,
                day,
                spent_usd=spent,
                reserved_usd=reserved,
            )
            state_row = conn.execute(
                """
                SELECT mode, budget_refusals, last_reason
                FROM day_state WHERE day=?
                """,
                (day.isoformat(),),
            ).fetchone()
            if state_row is None:
                mode = DegradationMode.NORMAL
                refusals = 0
                last_reason: str | None = None
            else:
                mode = _parse_mode(state_row[0])
                refusals = _from_stored_int(
                    state_row[1], "day_state.budget_refusals"
                )
                last_reason = state_row[2]
                if last_reason is not None and not isinstance(last_reason, str):
                    raise LedgerCorruptError(
                        "day_state.last_reason must be TEXT or NULL"
                    )
            calls = conn.execute(
                """
                SELECT role, provider, status, prompt_tokens, cached_tokens,
                       cache_write_tokens, completion_tokens, reasoning_tokens,
                       cost_usd, savings_usd
                FROM calls WHERE day=?
                ORDER BY created_at, call_id
                """,
                (day.isoformat(),),
            ).fetchall()
        by_role: dict[str, int] = {}
        by_provider: dict[str, int] = {}
        by_status: dict[str, int] = {}
        prompt_tokens = 0
        cached_tokens = 0
        cache_write_tokens = 0
        completion_tokens = 0
        reasoning_tokens = 0
        reconciled_cost = Decimal("0")
        savings = Decimal("0")
        for (
            call_role,
            call_provider,
            call_status,
            prompt,
            cached,
            cache_write,
            completion,
            reasoning,
            cost_text,
            savings_text,
        ) in calls:
            call_role = _parse_call_role(call_role)
            call_provider = _parse_call_provider(call_provider)
            call_status = _parse_call_status(call_status)
            by_role[call_role] = by_role.get(call_role, 0) + 1
            by_provider[call_provider] = by_provider.get(call_provider, 0) + 1
            by_status[call_status] = by_status.get(call_status, 0) + 1
            if call_status != "reconciled":
                continue
            prompt_tokens += (
                _from_stored_int(
                    prompt, "calls.prompt_tokens", nullable=True
                )
                or 0
            )
            cached_tokens += (
                _from_stored_int(
                    cached, "calls.cached_tokens", nullable=True
                )
                or 0
            )
            cache_write_tokens += (
                _from_stored_int(
                    cache_write, "calls.cache_write_tokens", nullable=True
                )
                or 0
            )
            completion_tokens += (
                _from_stored_int(
                    completion, "calls.completion_tokens", nullable=True
                )
                or 0
            )
            reasoning_tokens += (
                _from_stored_int(
                    reasoning, "calls.reasoning_tokens", nullable=True
                )
                or 0
            )
            if cost_text is not None:
                reconciled_cost = _exact_add(
                    reconciled_cost,
                    _from_text(cost_text, "calls.cost_usd"),
                )
            if savings_text is not None:
                savings = _exact_add(
                    savings,
                    _from_text(savings_text, "calls.savings_usd"),
                )
        hit_rate = (
            Decimal(cached_tokens) / Decimal(prompt_tokens)
            if prompt_tokens > 0
            else Decimal("0")
        )
        effective_limit = min(limit, self._daily_limit_usd)
        remaining = _exact_sub(
            _exact_sub(effective_limit, spent),
            reserved,
        )
        if _exact_lt(remaining, Decimal("0")):
            remaining = Decimal("0")
        return {
            "day": day.isoformat(),
            "limit_usd": limit,
            "spent_usd": spent,
            "reserved_usd": reserved,
            "remaining_usd": remaining,
            "spent": spent,
            "reserved": reserved,
            "remaining": remaining,
            "mode": mode,
            "budget_refusals": refusals,
            "last_reason": last_reason,
            "calls": {
                "total": len(calls),
                "by_role": by_role,
                "by_provider": by_provider,
                "by_status": by_status,
            },
            "call_count": len(calls),
            "calls_by_role": by_role,
            "calls_by_provider": by_provider,
            "calls_by_status": by_status,
            "prompt_tokens": prompt_tokens,
            "cached_tokens": cached_tokens,
            "cache_write_tokens": cache_write_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning_tokens,
            "reconciled_cost_usd": reconciled_cost,
            "cache_hit_rate": hit_rate,
            "savings_usd": savings,
        }


# ---------------------------------------------------------------------------
# SPEC-W7-05: offensive runtime budget, equity soft governor, C_intel, demotion
# ---------------------------------------------------------------------------


def offensive_runtime_budget() -> dict[str, Decimal]:
    """Offensive hard runtime default: ``$0.10 + $0.05 = $0.15/day``."""
    return {
        "system2_usd": OFFENSIVE_SYSTEM2_DAILY_USD,
        "system1_usd": OFFENSIVE_SYSTEM1_DAILY_USD,
        "total_usd": OFFENSIVE_RUNTIME_DAILY_USD,
    }


def _coerce_decimal(value: Any, field_name: str) -> Decimal:
    """Coerce an int/float/str/Decimal monetary input to ``Decimal``.

    Floats go via ``str()`` so no binary noise enters accounting; bools,
    non-finite values, and unparseable inputs raise ``ValueError``.
    """
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be Decimal-compatible (got bool)")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite (got {value!r})")
        number = Decimal(str(value))
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except (InvalidOperation, ValueError):
            raise ValueError(f"{field_name} must be Decimal-compatible (got {value!r})") from None
    else:
        raise ValueError(f"{field_name} must be Decimal-compatible (got {type(value).__name__})")
    if not number.is_finite():
        raise ValueError(f"{field_name} must be finite (got {value!r})")
    _require_sane_exponent(number, field_name, ValueError)
    return number


def equity_soft_cap_usd(total_equity: Any) -> Decimal:
    """Equity-scaled soft cap ``min(0.12, 0.015 * total_equity / 365)``.

    At ``$1,000`` equity this is ``~$0.041/day``; at ``$5,000`` it pins to
    ``$0.12/day``.  Exact ``Decimal`` arithmetic; ``total_equity`` must be
    a finite ``Decimal``-compatible value ``>= 0``.
    """
    equity = _coerce_decimal(total_equity, "total_equity")
    if equity < 0:
        raise ValueError("total_equity must be >= 0")
    with localcontext() as ctx:
        ctx.prec = 40
        scaled = SOFT_CAP_RATE * equity / Decimal("365.0")
    return min(SOFT_CAP_MAX_USD, scaled)


# Spec shorthand name for the same soft-cap function.
soft_cap_usd = equity_soft_cap_usd


def should_defer_tier_a_batch(
    *,
    urgent: bool,
    spent_usd: Any,
    total_equity: Any,
) -> bool:
    """Whether a non-urgent Tier-A batch digest must be deferred today.

    Urgent work is never deferred.  ``$0`` AGY (Tier-B) and System 1 calls
    are never owned by this governor (it only gates Tier-A batch digests),
    so they are always preserved.  A non-urgent batch is deferred once
    today's spend has reached the equity-scaled soft cap.
    """
    if not isinstance(urgent, bool):
        raise ValueError("urgent must be bool")
    if urgent:
        return False
    spent = _coerce_decimal(spent_usd, "spent_usd")
    if spent < 0:
        raise ValueError("spent_usd must be >= 0")
    return _exact_gt(spent, equity_soft_cap_usd(total_equity)) or _exact_eq(
        spent, equity_soft_cap_usd(total_equity)
    )


@dataclass(frozen=True)
class IntelCostBooking:
    """Exact per-trade intelligence cost (``C_intel``) for PnL accounting."""

    trade_id: str
    sleeve: str
    C_intel_usd: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.trade_id, str) or not self.trade_id.strip():
            raise ValueError("trade_id must be a non-empty string")
        if not isinstance(self.sleeve, str) or not self.sleeve.strip():
            raise ValueError("sleeve must be a non-empty string")
        if not isinstance(self.C_intel_usd, Decimal):
            raise ValueError("C_intel_usd must be Decimal")
        if not self.C_intel_usd.is_finite():
            raise ValueError("C_intel_usd must be finite")
        if self.C_intel_usd < 0:
            raise ValueError("C_intel_usd must be >= 0")
        _require_sane_exponent(self.C_intel_usd, "C_intel_usd", ValueError)


def aggregate_intel_cost(bookings: Sequence[IntelCostBooking]) -> Decimal:
    """Sum exact per-trade ``C_intel`` bookings for one sleeve."""
    total = Decimal("0")
    for booking in bookings:
        if not isinstance(booking, IntelCostBooking):
            raise ValueError("bookings must be IntelCostBooking instances")
        total = _exact_add(total, booking.C_intel_usd)
    return total


def apply_intel_cost_to_pnl(
    gross_pnl_usd: Any, c_intel_usd: Any
) -> Decimal:
    """Net PnL after booking one trade's exact ``C_intel``."""
    gross = _coerce_decimal(gross_pnl_usd, "gross_pnl_usd")
    c_intel = _coerce_decimal(c_intel_usd, "c_intel_usd")
    if c_intel < 0:
        raise ValueError("c_intel_usd must be >= 0")
    return _exact_sub(gross, c_intel)


def evaluate_ai_roi_demotion(
    sleeve_ai_cost_30d: Any,
    sleeve_gross_profit_30d: Any,
    days_active: int,
) -> bool:
    """Day-60 ROI demotion predicate (SPEC-W7-05).

    Returns ``True`` (auto-demote the sleeve to deterministic + ``$0``
    AGY-only) when ``days_active >= 60`` and either AI spend exceeds 10%
    of gross profit or gross profit is ``<= 0``.  Returns ``False`` before
    Day 60 or when AI spend is ``<= 10%`` of positive gross profit.
    """
    ai_cost = _coerce_decimal(sleeve_ai_cost_30d, "sleeve_ai_cost_30d")
    gross = _coerce_decimal(sleeve_gross_profit_30d, "sleeve_gross_profit_30d")
    if ai_cost < 0:
        raise ValueError("sleeve_ai_cost_30d must be >= 0")
    if isinstance(days_active, bool) or not isinstance(days_active, int):
        raise ValueError("days_active must be an int")
    if days_active < 0:
        raise ValueError("days_active must be >= 0")
    if days_active < ROI_DEMOTION_MIN_DAYS:
        return False
    if gross <= 0:
        return True
    with localcontext() as ctx:
        ctx.prec = 40
        threshold = ROI_DEMOTION_COST_RATIO * gross
    return _exact_gt(ai_cost, threshold)


__all__ = [
    "LEDGER_SCHEMA_VERSION",
    "DAILY_LIMIT_USD",
    "MAX_DAILY_LIMIT_USD",
    "RESERVATION_SAFETY_MULTIPLIER",
    "HALT_REFUSAL_THRESHOLD",
    "OFFENSIVE_SYSTEM2_DAILY_USD",
    "OFFENSIVE_SYSTEM1_DAILY_USD",
    "OFFENSIVE_RUNTIME_DAILY_USD",
    "SOFT_CAP_MAX_USD",
    "SOFT_CAP_RATE",
    "ROI_DEMOTION_MIN_DAYS",
    "ROI_DEMOTION_COST_RATIO",
    "DegradationMode",
    "LedgerError",
    "LedgerCorruptError",
    "HaltIntelError",
    "ReservationRefusedError",
    "Reservation",
    "ReconciledCall",
    "DayTotals",
    "BudgetLedger",
    "IntelCostBooking",
    "estimate_max_cost_usd",
    "compute_actual_cost_usd",
    "offensive_runtime_budget",
    "equity_soft_cap_usd",
    "soft_cap_usd",
    "should_defer_tier_a_batch",
    "aggregate_intel_cost",
    "apply_intel_cost_to_pnl",
    "evaluate_ai_roi_demotion",
]
