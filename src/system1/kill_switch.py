"""Deterministic System 1 kill switch (SPEC-W5-01). engage() latches in
memory FIRST so an OSError persisting the kill file still fails closed."""
from __future__ import annotations
import json, logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from src.system1.ledger import SystemOneBudgetLedger

logger = logging.getLogger(__name__)
SCHEMA_ERROR_TRIP_THRESHOLD = 3


@dataclass(frozen=True)
class KillSwitchStatus:
    engaged: bool
    reason: str | None
    enabled_flag: bool
    env_kill_flag: bool
    file_latched: bool
    ledger_halted: bool
    in_memory_latched: bool
    consecutive_schema_errors: int
    engagement_count: int


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SystemOneKillSwitch:
    def __init__(self, *, kill_file_path: str | Path | None = None, ledger: SystemOneBudgetLedger | None = None, enabled: bool | None = None, env_kill_switch: bool | None = None, schema_error_threshold: int = SCHEMA_ERROR_TRIP_THRESHOLD, clock: Callable[[], datetime] | None = None) -> None:
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("enabled must be bool or None")
        if env_kill_switch is not None and not isinstance(env_kill_switch, bool):
            raise ValueError("env_kill_switch must be bool or None")
        if isinstance(schema_error_threshold, bool) or not isinstance(schema_error_threshold, int) or schema_error_threshold < 1:
            raise ValueError("schema_error_threshold must be an int >= 1")
        if clock is not None and not callable(clock):
            raise ValueError("clock must be callable")
        # None = caller did not wire the config flag: standalone default is
        # enabled / not env-killed (production wiring passes config values).
        self._enabled = True if enabled is None else enabled
        self._env_kill = False if env_kill_switch is None else env_kill_switch
        self._kill_file_path = Path(kill_file_path) if kill_file_path is not None else None
        self._ledger, self._threshold = ledger, schema_error_threshold
        self._clock: Callable[[], datetime] = clock or _utc_now
        self._in_memory, self._reason, self._consecutive, self._engagements = False, None, 0, 0

    @staticmethod
    def _check(v: datetime) -> datetime:
        if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("now/clock must return a timezone-aware datetime")
        return v.astimezone(timezone.utc)

    def _file(self) -> tuple[bool, str | None]:
        if self._kill_file_path is None:
            return False, None
        try:
            if not self._kill_file_path.exists():
                return False, None
            data = json.loads(self._kill_file_path.read_text(encoding="utf-8"))
            return True, data.get("reason") if isinstance(data, dict) and isinstance(data.get("reason"), str) else "kill_file"
        except (OSError, ValueError):
            return True, "kill_file"

    def _ledger_halted(self, now: datetime | None) -> bool:
        if self._ledger is None:
            return False
        try:
            return bool(self._ledger.is_halted(now=now) if now is not None else self._ledger.is_halted())
        except TypeError:
            try:
                return bool(self._ledger.is_halted())  # type: ignore[call-arg]
            except Exception:
                return True
        except Exception:
            # INV-31: Fail closed on any ledger error (corrupt/locked DB).
            return True

    def status(self, *, now: datetime | None = None) -> KillSwitchStatus:
        resolved_now = self._check(now if now is not None else self._clock())
        file_latched, file_reason = self._file()
        ledger_halted = self._ledger_halted(resolved_now)
        engaged = (not self._enabled) or self._env_kill or self._in_memory or file_latched or ledger_halted
        reason = self._reason if self._in_memory else file_reason if file_latched else None
        if reason is None and not self._enabled:
            reason = "disabled"
        if reason is None and self._env_kill:
            reason = "env_kill_switch"
        if reason is None and ledger_halted:
            reason = "ledger_halt"
        return KillSwitchStatus(engaged, reason, self._enabled, self._env_kill, file_latched, ledger_halted, self._in_memory, self._consecutive, self._engagements)

    def is_engaged(self, *, now: datetime | None = None) -> bool:
        return self.status(now=now).engaged

    def engage(self, reason: str, *, persist_file: bool = True, now: datetime | None = None) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        cur = self._check(now if now is not None else self._clock())
        self._in_memory, self._reason, self._engagements = True, reason.strip(), self._engagements + 1
        logger.error("[system1] KILL SWITCH %s", self._reason)
        if persist_file and self._kill_file_path is not None:
            try:
                self._kill_file_path.parent.mkdir(parents=True, exist_ok=True)
                self._kill_file_path.write_text(json.dumps({"reason": self._reason, "engaged_at": cur.isoformat(), "engagement_count": self._engagements}, sort_keys=True), encoding="utf-8")
            except OSError:
                logger.warning("[system1] KILL SWITCH latch in memory only; kill file write failed")

    def record_schema_error(self, reason: str = "schema_error", *, now: datetime | None = None) -> bool:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        self._consecutive += 1
        if self._consecutive >= self._threshold:
            self.engage(reason.strip(), now=now)
            return True
        return False

    def record_success(self) -> None:
        self._consecutive = 0  # never clears an engaged latch

    def clear(self, *, remove_file: bool = False) -> None:
        self._in_memory, self._reason, self._consecutive = False, None, 0
        if remove_file and self._kill_file_path is not None:
            try:
                self._kill_file_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("[system1] KILL SWITCH clear could not remove kill file")


__all__ = ["SCHEMA_ERROR_TRIP_THRESHOLD", "KillSwitchStatus", "SystemOneKillSwitch"]
