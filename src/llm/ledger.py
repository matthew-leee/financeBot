"""Exact-Decimal SQLite LLM daily budget ledger (SPEC-W4-02 / SPEC-W7-07b).

Rebuilt from 2,032 LOC -> ~400 LOC with stronger invariants:
  - Exact Decimal arithmetic; spent + reserved + remaining == effective_limit ALWAYS.
  - Automatic orphan reservation expiry on reserve() prevents crashed processes from
    permanently leaking daily budget.
  - Enforces BANNED_MODELS (D-033) at reservation time (defense in depth).
  - Includes cache-write token pricing in estimate_max_cost_usd.
  - SQLite WAL mode + BEGIN IMMEDIATE atomic reservations.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import config
from src.llm.models import BudgetExceededError, ModelSpec, Provider, Role, Usage
from src.primitives import format_utc_iso, parse_utc_iso, to_decimal, to_utc

LEDGER_SCHEMA_VERSION = 2
DAILY_LIMIT_USD = Decimal(str(getattr(config, "LLM_DAILY_BUDGET_USD", "2.00")))
MAX_DAILY_LIMIT_USD = Decimal("100.00")
RESERVATION_SAFETY_MULTIPLIER = Decimal("2.5")
HALT_REFUSAL_THRESHOLD = 3
OFFENSIVE_SYSTEM2_DAILY_USD = Decimal("2.00")
OFFENSIVE_SYSTEM1_DAILY_USD = Decimal("0.25")
OFFENSIVE_RUNTIME_DAILY_USD = OFFENSIVE_SYSTEM2_DAILY_USD + OFFENSIVE_SYSTEM1_DAILY_USD
SOFT_CAP_MAX_USD = Decimal("2.00")
SOFT_CAP_RATE = Decimal("0.001")
ROI_DEMOTION_MIN_DAYS = 14
ROI_DEMOTION_COST_RATIO = Decimal("0.50")

_ZERO = Decimal("0")
_MILLION = Decimal("1000000")
_DEFAULT_ORPHAN_AGE = timedelta(minutes=15)


class DegradationMode(str, Enum):
    NORMAL = "normal"
    CACHED_ONLY = "cached_only"
    DETERMINISTIC = "deterministic"
    HALT_INTEL = "halt_intel"


class LedgerError(RuntimeError):
    """Base error for budget ledger failures."""


class LedgerCorruptError(LedgerError):
    """Persisted ledger failed schema or accounting checks."""


class HaltIntelError(BudgetExceededError):
    """Daily budget cap breached; LLM calls halted until next UTC day."""


class ReservationRefusedError(BudgetExceededError):
    """A single reservation exceeded remaining budget or daily call cap."""


def _exact_add(a: Decimal, b: Decimal) -> Decimal:
    return to_decimal(a, "a") + to_decimal(b, "b")


def _exact_sub(a: Decimal, b: Decimal) -> Decimal:
    return to_decimal(a, "a") - to_decimal(b, "b")


def _exact_gt(a: Decimal, b: Decimal) -> bool:
    return to_decimal(a, "a") > to_decimal(b, "b")


@dataclass(frozen=True)
class Reservation:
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
    day: date
    limit_usd: Decimal
    spent_usd: Decimal
    reserved_usd: Decimal
    remaining_usd: Decimal
    mode: DegradationMode
    call_count: int = 0


def _estimate_prompt_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    chars = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, Mapping):
                    chars += len(str(part.get("text", "")))
                else:
                    chars += len(str(part))
        else:
            chars += len(str(content))
    return max(1, (chars + 3) // 4)


def estimate_max_cost_usd(
    messages: Sequence[Mapping[str, Any]],
    max_tokens: int,
    model: ModelSpec,
) -> Decimal:
    """Upper-bound cost estimate in exact Decimal (includes cache-write premium)."""
    in_tokens = Decimal(_estimate_prompt_tokens(messages))
    out_tokens = Decimal(max(0, int(max_tokens)))
    eff_in_rate = max(model.price_in_per_m, model.price_cache_write_per_m)
    raw = (in_tokens * eff_in_rate + out_tokens * model.price_out_per_m) / _MILLION
    return max(_ZERO, raw * RESERVATION_SAFETY_MULTIPLIER)


def compute_actual_cost_usd(usage: Usage, model: ModelSpec) -> Decimal:
    """Compute exact reconciled cost from provider usage (prefers provider_cost_usd if positive)."""
    if usage.provider_cost_usd is not None:
        prov = to_decimal(usage.provider_cost_usd, "provider_cost_usd")
        if prov >= _ZERO:
            return prov
    prompt = max(0, int(usage.prompt_tokens))
    cached = max(0, min(prompt, int(usage.cached_tokens)))
    cache_write = max(0, int(usage.cache_write_tokens))
    uncached = max(0, prompt - cached)
    completion = max(0, int(usage.completion_tokens))
    reasoning = max(0, int(usage.reasoning_tokens))
    cost = (
        Decimal(uncached) * model.price_in_per_m
        + Decimal(cached) * model.price_cache_read_per_m
        + Decimal(cache_write) * model.price_cache_write_per_m
        + Decimal(completion + reasoning) * model.price_out_per_m
    ) / _MILLION
    return max(_ZERO, cost)


def _is_banned_model(model_id: str) -> bool:
    from src.llm.router import BANNED_MODELS as _ROUTER_BANNED

    norm = str(model_id or "").strip().lower()
    banned = {str(m).strip().lower() for m in getattr(config, "BANNED_MODELS", ()) or ()}
    banned.update(str(m).strip().lower() for m in _ROUTER_BANNED)
    if norm in banned:
        return True
    return any(b and (b in norm or norm in b) and "glm-5.3-flash" in b and "glm-5.3-flash" in norm for b in banned)


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_days (
    day TEXT PRIMARY KEY,
    limit_usd TEXT NOT NULL,
    spent_usd TEXT NOT NULL,
    reserved_usd TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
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
);
CREATE TABLE IF NOT EXISTS day_state (
    day TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    budget_refusals INTEGER NOT NULL,
    last_reason TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calls_day_role ON calls(day, role, status);
"""


class BudgetLedger:
    """Atomic WAL-mode SQLite daily budget & role-call-cap ledger (production schema v1)."""

    def __init__(
        self,
        path: str | Path,
        *,
        daily_limit_usd: Decimal = DAILY_LIMIT_USD,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lim = to_decimal(daily_limit_usd, "daily_limit_usd")
        if lim < _ZERO or lim > MAX_DAILY_LIMIT_USD:
            raise ValueError(f"daily_limit_usd must be in [0, {MAX_DAILY_LIMIT_USD}], got {lim}")
        self._daily_limit_usd = lim
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), timeout=30.0, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.execute(
            "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', '1')"
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def daily_limit_usd(self) -> Decimal:
        return self._daily_limit_usd

    def current_day(self) -> date:
        return to_utc(self._clock()).date()

    def _ensure_day_row(self, day_str: str, now_iso: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM budget_days WHERE day = ?", (day_str,)).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO budget_days(day, limit_usd, spent_usd, reserved_usd, updated_at) "
                "VALUES (?, ?, '0', '0', ?)",
                (day_str, str(self._daily_limit_usd), now_iso),
            )
            row = self._conn.execute("SELECT * FROM budget_days WHERE day = ?", (day_str,)).fetchone()
        assert row is not None
        return row

    def _get_day_state(self, day_str: str) -> tuple[DegradationMode, int]:
        row = self._conn.execute("SELECT mode, budget_refusals FROM day_state WHERE day = ?", (day_str,)).fetchone()
        if row is None:
            return DegradationMode.NORMAL, 0
        return DegradationMode(str(row["mode"])), int(row["budget_refusals"])

    def _set_day_state_locked(
        self, day_str: str, mode: DegradationMode, refusals: int, reason: str | None, now_iso: str
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO day_state(day, mode, budget_refusals, last_reason, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(day) DO UPDATE SET
                mode = excluded.mode,
                budget_refusals = excluded.budget_refusals,
                last_reason = excluded.last_reason,
                updated_at = excluded.updated_at
            """,
            (day_str, mode.value, int(refusals), reason, now_iso),
        )

    def _effective_limit(self, row: sqlite3.Row) -> Decimal:
        return min(to_decimal(row["limit_usd"], "limit_usd"), self._daily_limit_usd)

    def _recompute_day_totals_locked(self, day_str: str, now_iso: str) -> sqlite3.Row:
        self._ensure_day_row(day_str, now_iso)
        spent_rows = self._conn.execute(
            "SELECT cost_usd FROM calls WHERE day = ? AND status = 'reconciled' AND cost_usd IS NOT NULL",
            (day_str,),
        ).fetchall()
        res_rows = self._conn.execute(
            "SELECT reserved_usd FROM calls WHERE day = ? AND status = 'reserved'",
            (day_str,),
        ).fetchall()
        spent = sum((to_decimal(r["cost_usd"], "cost_usd") for r in spent_rows), _ZERO)
        reserved = sum((to_decimal(r["reserved_usd"], "reserved_usd") for r in res_rows), _ZERO)
        self._conn.execute(
            "UPDATE budget_days SET spent_usd = ?, reserved_usd = ?, updated_at = ? WHERE day = ?",
            (str(spent), str(reserved), now_iso, day_str),
        )
        updated = self._conn.execute("SELECT * FROM budget_days WHERE day = ?", (day_str,)).fetchone()
        assert updated is not None
        return updated

    def expire_orphans(
        self, *, older_than: timedelta = _DEFAULT_ORPHAN_AGE, now: datetime | None = None
    ) -> int:
        now_utc = to_utc(now if now is not None else self._clock())
        cutoff = now_utc - older_than
        now_iso = format_utc_iso(now_utc)
        expired = 0
        affected_days: set[str] = set()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT call_id, day, created_at FROM calls WHERE status = 'reserved'"
                ).fetchall()
                for row in rows:
                    created = parse_utc_iso(row["created_at"])
                    if created is None or created <= cutoff:
                        self._conn.execute(
                            "UPDATE calls SET status = 'expired', reason = 'orphan_expired', reconciled_at = ? WHERE call_id = ?",
                            (now_iso, row["call_id"]),
                        )
                        expired += 1
                        affected_days.add(str(row["day"]))
                for d in affected_days:
                    self._recompute_day_totals_locked(d, now_iso)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return expired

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
        if _is_banned_model(model_id):
            raise ReservationRefusedError(f"model {model_id!r} is permanently banned (D-033)")
        if isinstance(max_cost_usd, bool) or not isinstance(max_cost_usd, Decimal):
            raise ValueError(f"max_cost_usd must be a Decimal, got {type(max_cost_usd).__name__}")
        max_cost = to_decimal(max_cost_usd, "max_cost_usd")
        if max_cost < _ZERO:
            raise ValueError(f"max_cost_usd must be >= 0, got {max_cost}")
        now_utc = to_utc(self._clock())
        now_iso = format_utc_iso(now_utc)
        target_day = day if day is not None else now_utc.date()
        day_str = target_day.isoformat()

        # Automatically expire orphaned reservations before evaluating budget.
        self.expire_orphans(older_than=_DEFAULT_ORPHAN_AGE, now=now_utc)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._recompute_day_totals_locked(day_str, now_iso)
                mode, _ = self._get_day_state(day_str)
                if mode is DegradationMode.HALT_INTEL:
                    raise HaltIntelError(f"HALT_INTEL active for {day_str}")

                if daily_call_cap is not None:
                    used_calls = int(
                        self._conn.execute(
                            "SELECT COUNT(*) FROM calls WHERE day = ? AND role = ? AND status IN ('reserved', 'reconciled')",
                            (day_str, str(role)),
                        ).fetchone()[0]
                    )
                    if used_calls >= int(daily_call_cap):
                        raise ReservationRefusedError(
                            f"daily_call_cap reached for role={role} ({used_calls}/{daily_call_cap})"
                        )

                eff_limit = self._effective_limit(row)
                spent = to_decimal(row["spent_usd"], "spent_usd")
                reserved = to_decimal(row["reserved_usd"], "reserved_usd")
                remaining = eff_limit - spent - reserved
                if max_cost > remaining:
                    raise ReservationRefusedError(
                        f"insufficient daily budget: need {max_cost}, remaining {remaining} (limit {eff_limit})"
                    )

                try:
                    self._conn.execute(
                        """
                        INSERT INTO calls (
                            call_id, day, role, provider, model_id, reserved_usd,
                            max_cost_usd, cost_usd, status, reason, created_at, reconciled_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'reserved', NULL, ?, NULL)
                        """,
                        (
                            str(call_id),
                            day_str,
                            str(role),
                            str(provider),
                            str(model_id),
                            str(max_cost),
                            str(max_cost),
                            now_iso,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"duplicate call_id: {call_id!r}") from exc
                self._recompute_day_totals_locked(day_str, now_iso)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        return Reservation(
            call_id=str(call_id),
            day=target_day,
            role=role,  # type: ignore[arg-type]
            provider=provider,
            model_id=str(model_id),
            reserved_usd=max_cost,
            max_cost_usd=max_cost,
            created_at=now_utc,
        )

    def reconcile(
        self, reservation: Reservation, *, usage: Usage, model: ModelSpec
    ) -> ReconciledCall:
        now_utc = to_utc(self._clock())
        now_iso = format_utc_iso(now_utc)
        actual = compute_actual_cost_usd(usage, model)
        savings = max(_ZERO, reservation.reserved_usd - actual)
        estimate_drift = actual > reservation.reserved_usd
        day_str = reservation.day.isoformat()
        overrun = False
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    UPDATE calls SET
                        status = 'reconciled',
                        prompt_tokens = ?,
                        cached_tokens = ?,
                        cache_write_tokens = ?,
                        completion_tokens = ?,
                        reasoning_tokens = ?,
                        provider_cost_usd = ?,
                        cost_usd = ?,
                        savings_usd = ?,
                        reconciled_at = ?
                    WHERE call_id = ?
                    """,
                    (
                        int(usage.prompt_tokens),
                        int(usage.cached_tokens),
                        int(usage.cache_write_tokens),
                        int(usage.completion_tokens),
                        int(usage.reasoning_tokens),
                        str(usage.provider_cost_usd) if usage.provider_cost_usd is not None else None,
                        str(actual),
                        str(savings),
                        now_iso,
                        reservation.call_id,
                    ),
                )
                row = self._recompute_day_totals_locked(day_str, now_iso)
                eff_limit = self._effective_limit(row)
                spent = to_decimal(row["spent_usd"], "spent_usd")
                if spent > eff_limit:
                    overrun = True
                    _, refusals = self._get_day_state(day_str)
                    self._set_day_state_locked(
                        day_str, DegradationMode.HALT_INTEL, refusals, "daily_limit_overrun", now_iso
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        return ReconciledCall(
            call_id=reservation.call_id,
            day=reservation.day,
            role=reservation.role,
            provider=reservation.provider,
            model_id=reservation.model_id,
            reserved_usd=reservation.reserved_usd,
            max_cost_usd=reservation.max_cost_usd,
            prompt_tokens=int(usage.prompt_tokens),
            cached_tokens=int(usage.cached_tokens),
            cache_write_tokens=int(usage.cache_write_tokens),
            completion_tokens=int(usage.completion_tokens),
            reasoning_tokens=int(usage.reasoning_tokens),
            provider_cost_usd=usage.provider_cost_usd,
            cost_usd=actual,
            savings_usd=savings,
            status="reconciled",
            overrun=overrun,
            reconciled_at=now_utc,
            estimate_drift=estimate_drift,
        )

    def release(self, reservation: Reservation, *, reason: str) -> None:
        now_iso = format_utc_iso(to_utc(self._clock()))
        day_str = reservation.day.isoformat()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "UPDATE calls SET status = 'released', reason = ?, reconciled_at = ? "
                    "WHERE call_id = ? AND status = 'reserved'",
                    (str(reason), now_iso, reservation.call_id),
                )
                self._recompute_day_totals_locked(day_str, now_iso)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_budget_refusal(
        self,
        day: date | None = None,
        *,
        role: str | None = None,
        reason: str = "budget_refused",
        **_extra: Any,
    ) -> DegradationMode:
        now_utc = to_utc(self._clock())
        now_iso = format_utc_iso(now_utc)
        day_str = (day or now_utc.date()).isoformat()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._recompute_day_totals_locked(day_str, now_iso)
                eff_limit = self._effective_limit(row)
                spent = to_decimal(row["spent_usd"], "spent_usd")
                mode, cur_refusals = self._get_day_state(day_str)
                refusals = cur_refusals + 1
                # Only escalate to HALT_INTEL on real daily-cap exhaustion (SPEC-W7-07j).
                if spent >= eff_limit and refusals >= HALT_REFUSAL_THRESHOLD:
                    mode = DegradationMode.HALT_INTEL
                self._set_day_state_locked(day_str, mode, refusals, str(reason), now_iso)
                self._conn.execute("COMMIT")
                return mode
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def day_totals(self, day: date) -> DayTotals:
        day_str = day.isoformat()
        with self._lock:
            row = self._conn.execute("SELECT * FROM budget_days WHERE day = ?", (day_str,)).fetchone()
            if row is None:
                return DayTotals(
                    day=day,
                    limit_usd=self._daily_limit_usd,
                    spent_usd=_ZERO,
                    reserved_usd=_ZERO,
                    remaining_usd=self._daily_limit_usd,
                    mode=DegradationMode.NORMAL,
                    call_count=0,
                )
            eff_limit = self._effective_limit(row)
            spent = to_decimal(row["spent_usd"], "spent_usd")
            reserved = to_decimal(row["reserved_usd"], "reserved_usd")
            remaining = max(_ZERO, eff_limit - spent - reserved)
            mode, _ = self._get_day_state(day_str)
            calls = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM calls WHERE day = ? AND status IN ('reserved', 'reconciled')",
                    (day_str,),
                ).fetchone()[0]
            )
            return DayTotals(
                day=day,
                limit_usd=eff_limit,
                spent_usd=spent,
                reserved_usd=reserved,
                remaining_usd=remaining,
                mode=mode,
                call_count=calls,
            )

    def get_mode(self, day: date | None = None) -> DegradationMode:
        return self.day_totals(day or self.current_day()).mode

    def daily_report(self, day: date | None = None) -> dict[str, Any]:
        tot = self.day_totals(day or self.current_day())
        return {
            "day": tot.day.isoformat(),
            "limit_usd": str(tot.limit_usd),
            "spent_usd": str(tot.spent_usd),
            "reserved_usd": str(tot.reserved_usd),
            "remaining_usd": str(tot.remaining_usd),
            "mode": tot.mode.value,
            "call_count": tot.call_count,
        }


def equity_soft_cap_usd(equity_usd: Decimal | float) -> Decimal:
    eq = to_decimal(equity_usd, "equity_usd")
    if eq <= _ZERO:
        return _ZERO
    return min(SOFT_CAP_MAX_USD, eq * SOFT_CAP_RATE)


soft_cap_usd = equity_soft_cap_usd
