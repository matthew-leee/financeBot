"""Dedicated $0.10/day SQLite ledger for System 1 (SPEC-W5-01).

Isolated from Wave 4 (never opens its ledger). WAL + busy_timeout +
BEGIN IMMEDIATE serialize threads/processes. All money is Decimal as text.
"""
from __future__ import annotations
import logging, math, os, sqlite3, uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)
SYSTEM1_LEDGER_SCHEMA_VERSION = 1
SYSTEM1_DAILY_LIMIT_USD = Decimal("0.25")
SYSTEM1_MAX_DAILY_LIMIT_USD = Decimal("25.00")
SYSTEM1_RESERVATION_SAFETY_MULTIPLIER = Decimal("1.10")
SYSTEM1_HALT_REFUSAL_THRESHOLD = 3
SYSTEM1_PRICE_IN_PER_M_USD = Decimal("0.020")
SYSTEM1_PRICE_OUT_PER_M_USD = Decimal("0.00")
_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS budget_days (day TEXT PRIMARY KEY, limit_usd TEXT NOT NULL, spent_usd TEXT NOT NULL, reserved_usd TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS reservations (reservation_id TEXT PRIMARY KEY, day TEXT NOT NULL, model_id TEXT NOT NULL, rubric_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, reserved_usd TEXT NOT NULL, estimated_input_tokens INTEGER NOT NULL, input_tokens INTEGER, output_tokens INTEGER, provider_cost_usd TEXT, cost_usd TEXT, status TEXT NOT NULL, reason TEXT, resolved_model TEXT, created_at TEXT NOT NULL, reconciled_at TEXT)",
    "CREATE TABLE IF NOT EXISTS day_state (day TEXT PRIMARY KEY, mode TEXT NOT NULL, budget_refusals INTEGER NOT NULL, last_reason TEXT, updated_at TEXT NOT NULL)",
)
_TABLES = {"schema_meta", "budget_days", "reservations", "day_state"}


class SystemOneLedgerError(RuntimeError):
    """Ledger could not be opened or updated safely."""


class SystemOneBudgetExceededError(SystemOneLedgerError):
    """Reservation refused (halted or insufficient budget)."""


class SystemOneMode(str, Enum):
    NORMAL = "normal"
    SYSTEM1_HALT = "system1_halt"


@dataclass(frozen=True)
class SystemOneUsage:
    input_tokens: int
    output_tokens: int
    provider_cost_usd: Decimal | None = None


@dataclass(frozen=True)
class SystemOneReservation:
    reservation_id: str
    day: date
    model_id: str
    rubric_id: str
    idempotency_key: str
    reserved_usd: Decimal
    estimated_input_tokens: int
    created_at: datetime


@dataclass(frozen=True)
class SystemOneDayTotals:
    day: date
    limit_usd: Decimal
    spent_usd: Decimal
    reserved_usd: Decimal
    remaining_usd: Decimal
    call_count: int
    refusal_count: int
    mode: SystemOneMode


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(v: Any, f: str = "clock") -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{f} must return a timezone-aware datetime")
    return v.astimezone(timezone.utc)


def _t(v: Decimal) -> str:
    return format(v, "f")


def _dec(v: Any, f: str) -> Decimal:
    if not isinstance(v, str):
        raise SystemOneLedgerError(f"{f} must be stored as decimal text")
    try:
        d = Decimal(v)
    except (InvalidOperation, ValueError):
        raise SystemOneLedgerError(f"{f} is not a valid Decimal: {v!r}") from None
    if not d.is_finite() or d < 0:
        raise SystemOneLedgerError(f"{f} must be finite and >= 0")
    return d


def _s(v: Any, f: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{f} must be a non-empty string")
    return v


def _price(v: Any, f: str) -> Decimal:
    if isinstance(v, bool) or not isinstance(v, Decimal) or not v.is_finite() or v < 0:
        raise ValueError(f"{f} must be a finite Decimal >= 0 (got {v!r})")
    return v


def _tok(v: Any, f: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError(f"{f} must be a non-negative int (got {v!r})")
    return v


class SystemOneBudgetLedger:
    """Durable, thread/process-safe $0.10/day System 1 budget ledger."""

    def __init__(self, db_path: str | Path, *, daily_limit_usd: Decimal = SYSTEM1_DAILY_LIMIT_USD, clock: Callable[[], datetime] | None = None) -> None:
        if isinstance(daily_limit_usd, bool) or not isinstance(daily_limit_usd, Decimal):
            raise ValueError(f"daily_limit_usd must be Decimal (got {type(daily_limit_usd).__name__})")
        if not daily_limit_usd.is_finite() or daily_limit_usd <= 0:
            raise ValueError(f"daily_limit_usd must be finite and > 0 (got {daily_limit_usd!r})")
        if daily_limit_usd > SYSTEM1_MAX_DAILY_LIMIT_USD:
            raise ValueError("daily_limit_usd must not exceed the hard $25.00/day ceiling")
        if not isinstance(db_path, (str, Path)):
            raise ValueError("path must be a str or Path")
        raw = os.fspath(db_path)
        if not isinstance(raw, str) or not raw.strip() or raw.strip() in (".", ":memory:") or "mode=memory" in raw.lower():
            raise ValueError("path must be a non-empty durable file path")
        if clock is not None and not callable(clock):
            raise ValueError("clock must be callable")
        self._path, self._daily_limit_usd = raw, daily_limit_usd
        self._clock: Callable[[], datetime] = clock or _utc_now
        _as_utc(self._clock())
        Path(raw).parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @property
    def path(self) -> str:
        return self._path

    @property
    def daily_limit_usd(self) -> Decimal:
        return self._daily_limit_usd

    def _now(self, now: datetime | None = None) -> datetime:
        return _as_utc(now, "now") if now is not None else _as_utc(self._clock())

    @staticmethod
    def _day(day: date | None, now: datetime) -> date:
        if day is None:
            return now.date()
        if isinstance(day, datetime) or not isinstance(day, date):
            raise ValueError(f"day must be a date (got {type(day).__name__})")
        return day

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self._path, isolation_level=None, timeout=15.0)
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA foreign_keys=ON")
        return c

    @staticmethod
    def _err(e: sqlite3.Error) -> SystemOneLedgerError:
        return SystemOneLedgerError(f"system1 ledger SQLite failure: {e}")

    def _init(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            pre = os.path.getsize(self._path) > 0
        except OSError:
            pre = False
        try:
            conn = self._connect()
            row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            if row is None or str(row[0]).lower() != "wal":
                raise SystemOneLedgerError("system1 ledger could not enable WAL mode")
            if str(conn.execute("PRAGMA quick_check").fetchone()[0]).lower() != "ok":
                raise SystemOneLedgerError("system1 ledger failed quick_check")
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()}
                if not existing:
                    if pre:
                        raise SystemOneLedgerError("non-empty system1 ledger has no schema; refusing to rebuild")
                    for stmt in _TABLE_SQL:
                        conn.execute(stmt)
                    conn.execute("INSERT INTO schema_meta VALUES('schema_version', ?)", (str(SYSTEM1_LEDGER_SCHEMA_VERSION),))
                elif set(_TABLES) - existing:
                    raise SystemOneLedgerError(f"system1 ledger missing table(s) {sorted(set(_TABLES) - existing)!r}")
                else:
                    ver = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
                    if ver is None or ver[0] != str(SYSTEM1_LEDGER_SCHEMA_VERSION):
                        raise SystemOneLedgerError(f"system1 ledger schema version mismatch: {ver[0] if ver else None!r}")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            conn.execute("COMMIT")
        except SystemOneLedgerError:
            raise
        except sqlite3.Error as e:
            raise self._err(e) from None
        finally:
            if conn is not None:
                conn.close()

    @contextmanager
    def _tx(self, write: bool = True) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except sqlite3.Error as e:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise self._err(e) from None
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

    @staticmethod
    def _ensure(conn: sqlite3.Connection, day: date, limit: Decimal, now: datetime) -> tuple[Decimal, Decimal, Decimal]:
        conn.execute("INSERT INTO budget_days VALUES (?, ?, '0', '0', ?) ON CONFLICT(day) DO NOTHING", (day.isoformat(), _t(limit), now.isoformat()))
        r = conn.execute("SELECT limit_usd, spent_usd, reserved_usd FROM budget_days WHERE day=?", (day.isoformat(),)).fetchone()
        if r is None:
            raise SystemOneLedgerError(f"failed to create budget_days row for {day.isoformat()}")
        return _dec(r[0], "limit_usd"), _dec(r[1], "spent_usd"), _dec(r[2], "reserved_usd")

    @staticmethod
    def _mode(conn: sqlite3.Connection, day: date) -> tuple[SystemOneMode, int]:
        r = conn.execute("SELECT mode, budget_refusals FROM day_state WHERE day=?", (day.isoformat(),)).fetchone()
        if r is None:
            return SystemOneMode.NORMAL, 0
        try:
            mode = SystemOneMode(r[0])
        except (ValueError, TypeError):
            raise SystemOneLedgerError(f"unknown day_state.mode: {r[0]!r}") from None
        if isinstance(r[1], bool) or not isinstance(r[1], int) or r[1] < 0:
            raise SystemOneLedgerError("day_state.budget_refusals must be a non-negative int")
        return mode, r[1]

    @staticmethod
    def _set_mode(conn: sqlite3.Connection, day: date, mode: SystemOneMode, refusals: int, reason: str | None, now: datetime) -> None:
        conn.execute("INSERT INTO day_state VALUES (?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET mode=excluded.mode, budget_refusals=excluded.budget_refusals, last_reason=excluded.last_reason, updated_at=excluded.updated_at", (day.isoformat(), mode.value, refusals, reason, now.isoformat()))

    def estimate_max_cost_usd(self, payload_bytes: int, *, price_in_per_m: Decimal = SYSTEM1_PRICE_IN_PER_M_USD, price_out_per_m: Decimal = SYSTEM1_PRICE_OUT_PER_M_USD) -> Decimal:
        _tok(payload_bytes, "payload_bytes")
        _price(price_in_per_m, "price_in_per_m")
        _price(price_out_per_m, "price_out_per_m")
        est = math.ceil(payload_bytes / 2) + 128
        return (Decimal(est) * price_in_per_m / Decimal("1000000")) * SYSTEM1_RESERVATION_SAFETY_MULTIPLIER

    def compute_actual_cost_usd(self, usage: SystemOneUsage, *, price_in_per_m: Decimal = SYSTEM1_PRICE_IN_PER_M_USD, price_out_per_m: Decimal = SYSTEM1_PRICE_OUT_PER_M_USD) -> Decimal:
        if not isinstance(usage, SystemOneUsage):
            raise ValueError(f"usage must be a SystemOneUsage (got {type(usage).__name__})")
        _price(price_in_per_m, "price_in_per_m")
        _price(price_out_per_m, "price_out_per_m")
        i, o = _tok(usage.input_tokens, "input_tokens"), _tok(usage.output_tokens, "output_tokens")
        prov = _price(usage.provider_cost_usd, "provider_cost_usd") if usage.provider_cost_usd is not None else None
        computed = (Decimal(i) * price_in_per_m + Decimal(o) * price_out_per_m) / Decimal("1000000")
        return max(computed, prov) if prov is not None else computed

    def reserve(self, *, model_id: str, rubric_id: str, idempotency_key: str, payload_bytes: int, now: datetime | None = None) -> SystemOneReservation:
        model_id, rubric_id, idempotency_key = _s(model_id, "model_id"), _s(rubric_id, "rubric_id"), _s(idempotency_key, "idempotency_key")
        _tok(payload_bytes, "payload_bytes")
        reserved, est = self.estimate_max_cost_usd(payload_bytes), math.ceil(payload_bytes / 2) + 128
        cur = self._now(now)
        day = cur.date()
        result: SystemOneReservation | None = None
        refusal: tuple[int, Decimal, Decimal, Decimal] | None = None
        with self._tx() as conn:
            limit, spent, held = self._ensure(conn, day, self._daily_limit_usd, cur)
            eff = min(limit, self._daily_limit_usd)
            mode, refusals = self._mode(conn, day)
            if mode is SystemOneMode.SYSTEM1_HALT:
                raise SystemOneBudgetExceededError(f"[system1] SYSTEM1_HALT active for {day.isoformat()}")
            if spent + held + reserved > eff:
                refusals += 1
                self._set_mode(conn, day, SystemOneMode.SYSTEM1_HALT if refusals >= SYSTEM1_HALT_REFUSAL_THRESHOLD else mode, refusals, "budget_refusal", cur)
                refusal = (refusals, spent, held, eff)
            else:
                rid = uuid.uuid4().hex
                conn.execute("UPDATE budget_days SET reserved_usd=?, updated_at=? WHERE day=?", (_t(held + reserved), cur.isoformat(), day.isoformat()))
                conn.execute("INSERT INTO reservations(reservation_id, day, model_id, rubric_id, idempotency_key, reserved_usd, estimated_input_tokens, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved', ?)", (rid, day.isoformat(), model_id, rubric_id, idempotency_key, _t(reserved), est, cur.isoformat()))
                result = SystemOneReservation(rid, day, model_id, rubric_id, idempotency_key, reserved, est, cur)
        if refusal is not None:
            n, spent, held, eff = refusal
            if n >= SYSTEM1_HALT_REFUSAL_THRESHOLD:
                logger.error("[system1] SYSTEM1_HALT day=%s refusals=%s", day.isoformat(), n)
            raise SystemOneBudgetExceededError(f"[system1] insufficient budget: day={day.isoformat()} spent_usd={_t(spent)} reserved_usd={_t(held)} max_cost_usd={_t(reserved)} limit_usd={_t(eff)}")
        assert result is not None
        return result

    def _reserved_row(self, conn: sqlite3.Connection, r: SystemOneReservation) -> Decimal:
        if not isinstance(r, SystemOneReservation):
            raise ValueError("reservation must be a SystemOneReservation")
        row = conn.execute("SELECT day, model_id, rubric_id, idempotency_key, reserved_usd, status FROM reservations WHERE reservation_id=?", (r.reservation_id,)).fetchone()
        if row is None:
            raise ValueError(f"unknown reservation: {r.reservation_id!r}")
        if row[5] != "reserved":
            raise ValueError(f"reservation {r.reservation_id!r} is {row[5]!r}, not 'reserved'")
        if (row[0], row[1], row[2], row[3]) != (r.day.isoformat(), r.model_id, r.rubric_id, r.idempotency_key):
            raise ValueError("reservation identity does not match stored reservation")
        stored = _dec(row[4], "reserved_usd")
        if stored != r.reserved_usd:
            raise SystemOneLedgerError("reservation reserved_usd does not match stored value")
        return stored

    def reconcile(self, reservation: SystemOneReservation, *, usage: SystemOneUsage, resolved_model: str | None = None, now: datetime | None = None) -> Decimal:
        actual = self.compute_actual_cost_usd(usage)
        if resolved_model is not None:
            resolved_model = _s(resolved_model, "resolved_model")
        cur, overrun, spent_new, eff = self._now(now), False, Decimal("0"), self._daily_limit_usd
        with self._tx() as conn:
            stored = self._reserved_row(conn, reservation)
            limit, spent, held = self._ensure(conn, reservation.day, self._daily_limit_usd, cur)
            if held < stored:
                raise SystemOneLedgerError("ledger invariant violated: reserved_usd negative")
            eff, spent_new, overrun = min(limit, self._daily_limit_usd), spent + actual, spent + actual > min(limit, self._daily_limit_usd)
            conn.execute("UPDATE reservations SET input_tokens=?, output_tokens=?, provider_cost_usd=?, cost_usd=?, status='reconciled', resolved_model=?, reconciled_at=? WHERE reservation_id=?", (usage.input_tokens, usage.output_tokens, _t(usage.provider_cost_usd) if usage.provider_cost_usd is not None else None, _t(actual), resolved_model, cur.isoformat(), reservation.reservation_id))
            conn.execute("UPDATE budget_days SET spent_usd=?, reserved_usd=?, updated_at=? WHERE day=?", (_t(spent_new), _t(held - stored), cur.isoformat(), reservation.day.isoformat()))
            if overrun:
                _m, n = self._mode(conn, reservation.day)
                self._set_mode(conn, reservation.day, SystemOneMode.SYSTEM1_HALT, n, f"budget_overrun actual_usd={_t(actual)}", cur)
        if overrun:
            logger.error("[system1] OVERRUN day=%s actual_usd=%s spent_usd=%s limit_usd=%s remaining_usd=0", reservation.day.isoformat(), _t(actual), _t(spent_new), _t(eff))
        return actual

    def release(self, reservation: SystemOneReservation, *, reason: str, now: datetime | None = None) -> None:
        reason, cur = _s(reason, "reason"), self._now(now)
        with self._tx() as conn:
            stored = self._reserved_row(conn, reservation)
            _l, _s_, held = self._ensure(conn, reservation.day, self._daily_limit_usd, cur)
            if held < stored:
                raise SystemOneLedgerError("ledger invariant violated: reserved_usd negative")
            conn.execute("UPDATE reservations SET status='released', reason=? WHERE reservation_id=?", (reason, reservation.reservation_id))
            conn.execute("UPDATE budget_days SET reserved_usd=?, updated_at=? WHERE day=?", (_t(held - stored), cur.isoformat(), reservation.day.isoformat()))

    def expire_orphans(self, *, older_than: timedelta, now: datetime | None = None) -> int:
        if not isinstance(older_than, timedelta) or older_than < timedelta(0):
            raise ValueError("older_than must be a timedelta >= 0")
        cur = self._now(now)
        cutoff, expired = cur - older_than, 0
        with self._tx() as conn:
            for rid, day_t, res_t, created_t in conn.execute("SELECT reservation_id, day, reserved_usd, created_at FROM reservations WHERE status='reserved'").fetchall():
                try:
                    created, day = datetime.fromisoformat(created_t), date.fromisoformat(day_t)
                except (ValueError, TypeError):
                    raise SystemOneLedgerError("reservations row has corrupt timestamp/day") from None
                if created.tzinfo is None or created.astimezone(timezone.utc) >= cutoff:
                    continue
                stored = _dec(res_t, "reserved_usd")
                _l, _s_, held = self._ensure(conn, day, self._daily_limit_usd, cur)
                if held < stored:
                    raise SystemOneLedgerError("ledger invariant violated during orphan expiry")
                conn.execute("UPDATE reservations SET status='released', reason='orphan_expired' WHERE reservation_id=?", (rid,))
                conn.execute("UPDATE budget_days SET reserved_usd=?, updated_at=? WHERE day=?", (_t(held - stored), cur.isoformat(), day.isoformat()))
                expired += 1
        return expired

    def trip_halt(self, *, reason: str, day: date | None = None, now: datetime | None = None) -> None:
        reason, cur = _s(reason, "reason"), self._now(now)
        target = self._day(day, cur)
        with self._tx() as conn:
            self._ensure(conn, target, self._daily_limit_usd, cur)
            _m, n = self._mode(conn, target)
            self._set_mode(conn, target, SystemOneMode.SYSTEM1_HALT, n, reason, cur)
        logger.error("[system1] SYSTEM1_HALT day=%s reason=%s", target.isoformat(), reason)

    def is_halted(self, day: date | None = None, *, now: datetime | None = None) -> bool:
        cur = self._now(now)
        target = self._day(day, cur)
        with self._tx(write=False) as conn:
            mode, _n = self._mode(conn, target)
            if mode is SystemOneMode.SYSTEM1_HALT:
                return True
            r = conn.execute("SELECT limit_usd, spent_usd FROM budget_days WHERE day=?", (target.isoformat(),)).fetchone()
            return r is not None and _dec(r[1], "spent_usd") > min(_dec(r[0], "limit_usd"), self._daily_limit_usd)

    def day_totals(self, day: date | None = None, *, now: datetime | None = None) -> SystemOneDayTotals:
        cur = self._now(now)
        target = self._day(day, cur)
        with self._tx(write=False) as conn:
            r = conn.execute("SELECT limit_usd, spent_usd, reserved_usd FROM budget_days WHERE day=?", (target.isoformat(),)).fetchone()
            limit, spent, held = (self._daily_limit_usd, Decimal("0"), Decimal("0")) if r is None else (_dec(r[0], "limit_usd"), _dec(r[1], "spent_usd"), _dec(r[2], "reserved_usd"))
            mode, refusals = self._mode(conn, target)
            count = conn.execute("SELECT COUNT(*) FROM reservations WHERE day=?", (target.isoformat(),)).fetchone()
            call_count = int(count[0]) if count else 0
        remaining = min(limit, self._daily_limit_usd) - spent - held
        return SystemOneDayTotals(target, limit, spent, held, max(remaining, Decimal("0")), call_count, refusals, mode)

    def daily_report(self, day: date | None = None, *, now: datetime | None = None) -> dict[str, Any]:
        t = self.day_totals(day, now=now)
        with self._tx(write=False) as conn:
            by_status = {str(s): int(c) for s, c in conn.execute("SELECT status, COUNT(*) FROM reservations WHERE day=? GROUP BY status", (t.day.isoformat(),)).fetchall()}
            tok = conn.execute("SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) FROM reservations WHERE day=? AND status='reconciled'", (t.day.isoformat(),)).fetchone()
        return {"day": t.day.isoformat(), "limit_usd": t.limit_usd, "spent_usd": t.spent_usd, "reserved_usd": t.reserved_usd, "remaining_usd": t.remaining_usd, "call_count": t.call_count, "refusal_count": t.refusal_count, "budget_refusals": t.refusal_count, "mode": t.mode, "calls_by_status": by_status, "input_tokens": int(tok[0]) if tok else 0, "output_tokens": int(tok[1]) if tok else 0}


__all__ = ["SYSTEM1_LEDGER_SCHEMA_VERSION", "SYSTEM1_DAILY_LIMIT_USD", "SYSTEM1_MAX_DAILY_LIMIT_USD", "SYSTEM1_RESERVATION_SAFETY_MULTIPLIER", "SYSTEM1_HALT_REFUSAL_THRESHOLD", "SYSTEM1_PRICE_IN_PER_M_USD", "SYSTEM1_PRICE_OUT_PER_M_USD", "SystemOneLedgerError", "SystemOneBudgetExceededError", "SystemOneMode", "SystemOneUsage", "SystemOneReservation", "SystemOneDayTotals", "SystemOneBudgetLedger"]
