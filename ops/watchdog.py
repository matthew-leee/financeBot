"""financeBot dead-man's-switch watchdog (SPEC-W1-13).

Final goal: production-ready zero-blind-spot operations -- an independent monitor
that turns a silent bot into an alert within one 5-minute timer tick.

Why this file exists
--------------------
The 2026-10-14 -> 2026-10-23 outage (9 days, AMD -17% carried unmanaged) happened
because nothing watched the bot. ``Restart=on-failure`` cannot restart a *hung but
running* process, and no hook told anyone the bot had stopped making progress.
This module is the monitor: ``financebot-watchdog.timer`` starts
``watchdog.py --once`` every 5 minutes from its **own** unit, so it cannot be
starved by the bot's ``MemoryMax`` and cannot be silenced by the bot's own crash
loop (invariant I4).

Design constraints
------------------
* **Standard library only.** The monitor has to keep working when the bot's venv,
  third-party packages or project config are broken.  Importing ``config`` or any
  ``src`` module would couple the lifeboat to the ship, so paths are plain
  defaults plus environment overrides.
* **Pure evaluation core.** :func:`evaluate_health` is a deterministic function of
  a :class:`HealthSnapshot`; every piece of I/O (journalctl, systemctl, file
  mtimes, webhook) lives in a small helper the CLI wires together, so the rules
  can be tested offline and adversarially.
* **Never crash, never hang, never guess "healthy".** Every subprocess call has a
  timeout and converts any failure into a *"we could not see"* verdict.  A webhook
  timeout cannot hang the run or change the exit code (invariant I6: the journal
  entry is the alert of record; no paid SaaS required).

Exit-code contract
------------------
``systemd OnFailure=`` fires on a non-zero exit of ``ExecStart``, so::

    0 = ok (healthy), 1 = warn, 2 = critical

Invariants covered here (see ``specs/WAVE-1-foundation-and-ops.md``):

``I1`` simulated silence (``--simulate-silence 31m``) => critical, exit 2.
``I2`` healthy bot => ``ok``, exit 0, no alert (no alert fatigue).
``I3`` clock skew (timestamp in the future) => ``warn``, never a crash.
``I5`` journald persistence is configured in ``deploy/journald-financebot.conf``.
``I6`` journal alert always; webhook optional and timeout-bounded.

Where the signals come from (live mode)
---------------------------------------
============================  ================================================
signal                        source (override)
============================  ================================================
``telemetry_last``            newest ``[telemetry]`` line in ``journalctl -u
                              financebot`` (``--journal-since``, ``--journalctl``)
``service_active``            ``systemctl is-active financebot`` (``--unit``)
``broker_truth_last``         newest broker-evidence line in ``journalctl -u
                              financebot`` (a ``[telemetry]`` line carrying
                              ``equity=``/``positions=``/``broker_truth``, or
                              the deployed pass summary), else mtime of
                              ``models/portfolio_state.json``, else
                              ``models/account_ledger.db``, else the legacy
                              ``models/bot_state.json`` heartbeat
                              (``--broker-truth-path``)
``market_data_last``          newest ``[loop] ... price=`` line in
                              ``journalctl -u financebot``, else mtime of
                              ``data/feature_store/records.jsonl``, else the
                              ``data/feature_store`` dir, else the legacy
                              ``models/bot_state.json`` heartbeat
                              (``--market-data-path``)
``positions_open``            ``models/inventory_state.json`` /
                              ``portfolio_state.json`` FIFO lots (unreadable or
                              corrupt => ``None`` = unknown exposure)
============================  ================================================

Operating notes
---------------
* **Fail closed on "cannot see".** Three signals are tri-state on purpose and
  ``None`` never means healthy:

  * ``service_active is None`` (``systemctl is-active`` missing, timed out or
    unparseable) is ``critical/cannot_determine_service_state``. The old code
    assumed "active" here, which could report green over a stopped unit.
  * a missing ``market_data_last`` is ``critical/missing_market_data`` when the
    bot holds positions *or* the exposure is unknown, and only ``warn`` when a
    flat book is positively proven (the heartbeat still proves liveness).
  * an unreadable/corrupt ``inventory_state.json``/``portfolio_state.json`` is
    ``None`` exposure, never "flat": ``unknown_position_exposure`` is at least
    a ``warn``, and missing/stale market data or missing broker truth escalate
    it to ``critical``.

  An *absent* state artifact (a host that has never traded) is not corruption:
  it is treated as a verified-flat book. Corruption of a present artifact always
  wins over a readable flat sibling, because the unreadable file may be the
  authoritative book.
* **Missing artifacts are not stale artifacts.** With no ``market_data_last``
  there is nothing to age, which is why a verified-flat book only warns instead
  of reporting a stale read. But with open positions, an *unknown* broker truth
  is escalated to ``critical``: holding capital without a reconciled broker read
  is the blindness SPEC-W1-13 exists to catch. A legacy-engine host that holds
  inventory and writes no truth artifact is therefore critical by design -- point
  ``--broker-truth-path`` at the artifact that host does write (or wire
  ``src/account_sync``, OPERATIONS.md decision queue #3) instead of muting it.
* **Legacy per-pass heartbeat.** The legacy engine writes no
  ``portfolio_state.json`` and no feature store, so it stamps
  ``last_broker_truth_at`` / ``last_market_data_at`` into
  ``models/bot_state.json`` on every pass (``src/execution.py``
  ``_record_watchdog_heartbeat``). When the primary artifacts are absent the
  watchdog reads those keys, falling back to the file mtime (the legacy loop also
  advances that every pass), so a healthy legacy host reports ``ok`` instead of a
  permanent ``missing_market_data``. Only *absent* defaults are substituted: an
  explicitly supplied ``--broker-truth-path`` / ``--market-data-path`` is never
  overridden.
* **Journal heartbeats beat a stale state file.** ``models/bot_state.json`` on
  the pre-Wave-1 build is only rewritten by the 24h breaker anchor, while the
  loop journals *every* pass. The journal is therefore a second candidate source
  for the two data channels, and each channel reports the **newer of state file
  and journal** (a later stamp wins; nothing is ever made staler):

  * a ``[telemetry]`` line that carries broker evidence -- ``equity=``,
    ``positions=``, ``broker_truth``, or the deployed pass-summary fields
    ``submitted=``/``api_error_rate=`` (printed after the per-pass
    ``broker.get_risk_snapshot()``) -- is a ``broker_truth_last`` candidate;
  * a ``[loop] <SYM>: P(up)=... price=... action=...`` line is a
    ``market_data_last`` candidate, because that is the only live price the
    legacy build journals.

  A line that proves nothing about a channel (``[telemetry] pass=1``,
  ``[loop] unrelated``) is ignored, so the journal can only ever *freshen* the
  channel it actually evidences. The journal lookback is bounded by
  ``--journal-since`` (default 240 min), so this cannot resurrect an ancient
  heartbeat.
* **Trading windows.** ``--active-window HH:MM-HH:MM`` (UTC, ``end < start``
  wraps midnight) suppresses *everything* outside the window, so a deliberately
  parked equities-only engine does not page anyone overnight. Leave it unset for
  the 24/7 dual engine.
* **Drill.** ``--once --simulate-silence 31m`` fabricates a hung-but-running bot
  and must exit 2 (see OPERATIONS.md).
* **Journal permissions.** The watchdog runs as the unprivileged ``financebot``
  user, so that user must be able to read the system journal
  (``usermod -aG systemd-journal financebot`` + a re-login/unit restart). If it
  cannot, the verdict is ``critical/cannot_read_journal`` -- a monitor that cannot
  see must never report green -- so grant the read access once at install time.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import traceback
import urllib.request
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Literal, Sequence

__all__ = [
    "AlertResult",
    "CommandResult",
    "DEFAULT_DASHBOARD_HEALTH_TIMEOUT",
    "DEFAULT_DASHBOARD_HEALTH_URL",
    "DEFAULT_DASHBOARD_UNIT",
    "DEFAULT_NEWS_STATUS_FILE",
    "DEFAULT_VENUES_UNIT",
    "DashboardHealthSnapshot",
    "HealthSnapshot",
    "HealthVerdict",
    "JournalReading",
    "JournalWrite",
    "NEWS_STATUS_MAX_AGE",
    "NewsHealthSnapshot",
    "StateReading",
    "VenuesHealthSnapshot",
    "build_parser",
    "collect_dashboard_snapshot",
    "collect_news_snapshot",
    "collect_snapshot",
    "collect_venues_snapshot",
    "detect_positions_open",
    "evaluate_dashboard_health",
    "evaluate_health",
    "evaluate_news_health",
    "evaluate_venues_health",
    "main",
    "parse_active_window",
    "parse_duration",
    "probe_dashboard_health",
    "read_journal_telemetry",
    "read_service_active",
    "read_state_files",
    "send_alert",
    "trigger_systemd_alert",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# The bot prints exactly one of these per loop pass (src/execution.py); its
# absence is the heartbeat failure this watchdog exists to catch.
TELEMETRY_MARKER = "[telemetry]"
# The legacy engine also journals one ``[loop] <SYM>: P(up)=... price=...
# action=...`` line per processed symbol; that ``price=`` is the only live price
# a build without a feature store ever writes down.
LOOP_MARKER = "[loop]"
MARKET_DATA_TOKEN = "price="
# Fields that make a ``[telemetry]`` pass summary evidence of a broker read.
# ``equity=``/``positions=``/``broker_truth`` are the canonical pass-start
# fields. The deployed legacy build prints
# ``[telemetry] elapsed=... targets=... processed=... submitted=...
# market_open=... api_error_rate=...`` *after* fetching the trusted broker
# snapshot at the top of the pass, so those counters evidence the same per-pass
# broker cycle on a host whose ``models/bot_state.json`` only moves once a day.
BROKER_TRUTH_TOKENS: tuple[str, ...] = (
    "equity=",
    "positions=",
    "broker_truth",
    "submitted=",
    "api_error_rate=",
)

DEFAULT_UNIT = "financebot"
DEFAULT_VENUES_UNIT = "financebot-venues-runner.service"
DEFAULT_NEWS_STATUS_FILE = "live_news_status.json"
DEFAULT_DASHBOARD_UNIT = "financebot-dashboard.service"
DEFAULT_DASHBOARD_HEALTH_URL = "http://127.0.0.1:8501/_stcore/health"
DEFAULT_DASHBOARD_HEALTH_TIMEOUT = 5.0
WATCHDOG_TAG = "financebot-watchdog"
DEFAULT_ALERT_UNIT = "financebot-alert@watchdog.service"

Severity = Literal["ok", "warn", "critical"]
SEVERITY_RANK: dict[str, int] = {"ok": 0, "warn": 1, "critical": 2}
SEVERITY_EXIT_CODE: dict[str, int] = {"ok": 0, "warn": 1, "critical": 2}

# Contract defaults (SPEC-W1-13).  Every one is overridable from the CLI/env so a
# different engine cadence does not require editing this file.
TELEMETRY_MAX_AGE = timedelta(minutes=30)
VENUES_TELEMETRY_MAX_AGE = timedelta(minutes=30)
NEWS_STATUS_MAX_AGE = timedelta(minutes=30)
BROKER_MAX_AGE = timedelta(minutes=15)
DATA_MAX_AGE = timedelta(minutes=15)
DATA_CRITICAL_AGE_WITH_POSITIONS = timedelta(minutes=60)

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODELS_DIR = _REPO_ROOT / "models"
DEFAULT_BROKER_TRUTH_FILE = "portfolio_state.json"
DEFAULT_INVENTORY_FILE = "inventory_state.json"
ACCOUNT_LEDGER_FILE = "account_ledger.db"
# Legacy-engine per-pass heartbeats (SPEC-W1-13): the legacy loop stamps these
# ISO-8601 UTC keys into ``models/bot_state.json`` because it writes neither a
# broker-truth artifact nor a feature store.
DEFAULT_BOT_STATE_FILE = "bot_state.json"
BOT_STATE_BROKER_KEY = "last_broker_truth_at"
BOT_STATE_MARKET_KEY = "last_market_data_at"
# Market-data freshness has no per-loop heartbeat artifact today, so the watchdog
# falls back to the newest point-in-time store file (see OPERATIONS.md).
DEFAULT_MARKET_DATA_PATHS: tuple[Path, ...] = (
    _REPO_ROOT / "data" / "feature_store" / "records.jsonl",
    _REPO_ROOT / "data" / "feature_store",
)

DEFAULT_JOURNAL_SINCE_MINUTES = 240.0
DEFAULT_WEBHOOK_TIMEOUT = 5.0
DEFAULT_COMMAND_TIMEOUT = 15.0
_EPS_QTY = 1e-9

# Keys that are *not* position containers in the persisted state files.
_BOOKKEEPING_KEYS = frozenset(
    {
        "processed_fill_ids",
        "realized_pnl",
        "order_ref_price",
        "pending_buy_notional",
        "schema_version",
        "updated_at",
        "created_at",
        "version",
    }
)


# ---------------------------------------------------------------------------
# Verdict model (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HealthSnapshot:
    """One point-in-time view of the bot's externally observable signals.

    All timestamps must be timezone-aware (or are coerced to UTC) and are the
    *last known good* time for each channel, not the time of the check.

    The two exposure/liveness signals are tri-state so a monitor that cannot see
    never reports ``ok`` (SPEC-W1-13):

    * ``service_active=None`` (or ``service_state_known=False``) means
      ``systemctl`` could not be read => ``critical/cannot_determine_service_state``.
    * ``positions_open=None`` means the persisted book could not be read/parsed
      => ``unknown_position_exposure`` (warn, escalated to critical by missing
      or stale market data / missing broker truth).

    ``positions_open`` defaults to ``False`` so unit tests and the silence drill
    keep the documented flat-book baseline; live collection sets ``None`` when
    the state artifact is unreadable rather than quietly assuming flat.
    """

    now: datetime
    telemetry_last: datetime | None
    broker_truth_last: datetime | None
    market_data_last: datetime | None
    service_active: bool | None
    positions_open: bool | None = False
    journal_readable: bool = True
    service_state_known: bool = True


@dataclass(frozen=True)
class HealthVerdict:
    healthy: bool
    reasons: tuple[str, ...]
    severity: Severity
    exit_code: int = 0


def _as_utc(value: datetime) -> datetime:
    """Coerce a datetime to aware UTC; naive values are assumed to be UTC.

    The watchdog compares timestamps that come from journald, file mtimes and
    ``datetime.now``.  A naive/aware mix must never raise (invariant I3).
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _naive_clock(value: time) -> time:
    """Drop tzinfo so wall-clock windows compare regardless of input style."""
    return value.replace(tzinfo=None)


def _time_in_window(now_clock: time, window: tuple[time, time]) -> bool:
    """Return True when ``now_clock`` falls inside ``window``.

    ``start == end`` means "always in window".  ``start > end`` is a window that
    wraps midnight (typical for a UTC equity session that spans the date line).
    """
    start = _naive_clock(window[0])
    end = _naive_clock(window[1])
    clock = _naive_clock(now_clock)
    if start == end:
        return True
    if start < end:
        return start <= clock <= end
    return clock >= start or clock <= end


def evaluate_health(
    snap: HealthSnapshot,
    *,
    telemetry_max_age: timedelta = TELEMETRY_MAX_AGE,
    broker_max_age: timedelta = BROKER_MAX_AGE,
    data_max_age: timedelta = DATA_MAX_AGE,
    data_critical_age_with_positions: timedelta = DATA_CRITICAL_AGE_WITH_POSITIONS,
    active_window: tuple[time, time] | None = None,
    positions_open: bool | None = None,
) -> HealthVerdict:
    """Evaluate a snapshot against the SPEC-W1-13 rules.

    Check order matters, and is deliberate:

    1. Outside the configured active window the bot is *parked on purpose*, so
       ``ok`` (``outside_window``) -- anything else here would create alert
       fatigue for a correctly idling equities-only engine (invariant I2).
    2. An unreadable journal means the watchdog is blind: ``critical``
       (``cannot_read_journal``) and we stop, because every other signal below
       would be a guess.  Inside an active window this can never be reported as
       ``ok`` -- the only way to a green verdict is rule 1 (no window, or
       outside it).
    3. Clock skew (``timestamp > now``) is a ``warn``: the measurement is not
       trustworthy, but it is not proof the bot is dead (NTP step, host clock
       correction).  Never raises.
    4. Everything else accumulates reasons and reports the worst severity.

    ``positions_open`` overrides ``snap.positions_open`` when provided, so an
    operator (or a test) can evaluate "what if we were holding inventory?".
    Because ``None`` on the *snapshot* means "exposure unknown", an override of
    ``True``/``False`` is authoritative and the snapshot's ``None`` is used only
    when no override is supplied.
    """
    if active_window is not None and not _time_in_window(_as_utc(snap.now).time(), active_window):
        return HealthVerdict(healthy=True, reasons=("outside_window",), severity="ok", exit_code=0)

    if not snap.journal_readable:
        return HealthVerdict(
            healthy=False,
            reasons=("cannot_read_journal",),
            severity="critical",
            exit_code=SEVERITY_EXIT_CODE["critical"],
        )

    now = _as_utc(snap.now)
    exposure = snap.positions_open if positions_open is None else positions_open
    holds_positions = exposure is True
    exposure_unknown = exposure is None

    reasons: list[str] = []
    severity: str = "ok"

    def note(reason: str, level: str) -> None:
        nonlocal severity
        if reason not in reasons:
            reasons.append(reason)
        if SEVERITY_RANK[level] > SEVERITY_RANK[severity]:
            severity = level

    def age_of(stamp: datetime | None) -> timedelta | None:
        return None if stamp is None else now - _as_utc(stamp)

    # -- 3. clock skew ------------------------------------------------------
    # A future timestamp can make every staleness test below look "fresh", so it
    # must be surfaced rather than silently trusted.
    ages = {
        "telemetry_last": age_of(snap.telemetry_last),
        "broker_truth_last": age_of(snap.broker_truth_last),
        "market_data_last": age_of(snap.market_data_last),
    }
    if any(age is not None and age < timedelta(0) for age in ages.values()):
        note("future_timestamp", "warn")

    # -- 4. process liveness ------------------------------------------------
    # `systemctl` unavailable/timed out/unparseable => the state is UNKNOWN, and
    # a monitor that cannot see the unit must never report green (fail closed).
    if not snap.service_state_known or snap.service_active is None:
        note("cannot_determine_service_state", "critical")
    elif snap.service_active is False:
        note("service_inactive", "critical")

    # -- 5. heartbeat -------------------------------------------------------
    telemetry_age = ages["telemetry_last"]
    if telemetry_age is None or telemetry_age > telemetry_max_age:
        note("missing_telemetry", "critical")

    # -- 6. exposure --------------------------------------------------------
    # Not knowing whether capital is deployed is never "healthy". It stays a
    # warn while every other channel is provably fresh; the data/broker rules
    # below escalate it to critical because stops and exits go blind.
    if exposure_unknown:
        note("unknown_position_exposure", "warn")

    # -- 7. broker truth ----------------------------------------------------
    # "Unknown" broker state is only tolerated while provably flat: with capital
    # deployed (or exposure unknown), failing to reconcile against the broker is
    # as dangerous as a stale read.
    broker_age = ages["broker_truth_last"]
    if broker_age is None:
        if holds_positions or exposure_unknown:
            note("stale_broker_truth", "critical")
    elif broker_age > broker_max_age:
        note("stale_broker_truth", "critical")

    # -- 8. market data -----------------------------------------------------
    data_age = ages["market_data_last"]
    if data_age is None:
        # Missing is not fresh: with capital deployed (or exposure unknown) the
        # bot cannot price an exit, so that is critical. A verified-flat book
        # only warns -- the heartbeat already proves liveness there.
        note(
            "missing_market_data",
            "critical" if (holds_positions or exposure_unknown) else "warn",
        )
    elif data_age > data_max_age:
        if holds_positions and data_age > data_critical_age_with_positions:
            note("stale_market_data_with_positions", "critical")
        elif exposure_unknown:
            # Exposure cannot be bounded => stale prices mean blind stops.
            note("stale_market_data_with_positions", "critical")
        else:
            note("stale_market_data", "warn")

    if severity == "ok":
        return HealthVerdict(healthy=True, reasons=("healthy",), severity="ok", exit_code=0)

    final_severity: Severity = "critical" if severity == "critical" else "warn"
    return HealthVerdict(
        healthy=False,
        reasons=tuple(reasons),
        severity=final_severity,
        exit_code=SEVERITY_EXIT_CODE[final_severity],
    )


# ---------------------------------------------------------------------------
# Venues tournament monitoring (SPEC-W7-06, opt-in --check-venues)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VenuesHealthSnapshot:
    """One point-in-time view of the ``financebot-venues`` tournament unit."""

    now: datetime
    telemetry_last: datetime | None
    service_active: bool | None
    journal_readable: bool = True
    service_state_known: bool = True


def evaluate_venues_health(
    snap: VenuesHealthSnapshot,
    *,
    telemetry_max_age: timedelta = VENUES_TELEMETRY_MAX_AGE,
) -> HealthVerdict:
    """Pure fail-closed evaluation of the venues tournament unit.

    An unreadable journal, an unknown/inactive unit, or a silent
    tournament (no fresh ``[telemetry]`` line) is ``critical``;
    a future timestamp is ``warn`` (never a crash).  Never raises.
    """
    if not snap.journal_readable:
        return HealthVerdict(
            healthy=False,
            reasons=("venues_cannot_read_journal",),
            severity="critical",
            exit_code=SEVERITY_EXIT_CODE["critical"],
        )
    now = _as_utc(snap.now)
    reasons: list[str] = []
    severity: str = "ok"

    def note(reason: str, level: str) -> None:
        nonlocal severity
        if reason not in reasons:
            reasons.append(reason)
        if SEVERITY_RANK[level] > SEVERITY_RANK[severity]:
            severity = level

    telemetry_age = (
        None if snap.telemetry_last is None else now - _as_utc(snap.telemetry_last)
    )
    if telemetry_age is not None and telemetry_age < timedelta(0):
        note("venues_future_timestamp", "warn")
    if not snap.service_state_known or snap.service_active is None:
        note("venues_cannot_determine_service_state", "critical")
    elif snap.service_active is False:
        note("venues_service_inactive", "critical")
    if telemetry_age is None or telemetry_age > telemetry_max_age:
        note("venues_missing_telemetry", "critical")
    if severity == "ok":
        return HealthVerdict(healthy=True, reasons=("healthy",), severity="ok", exit_code=0)
    final_severity: Severity = "critical" if severity == "critical" else "warn"
    return HealthVerdict(
        healthy=False,
        reasons=tuple(reasons),
        severity=final_severity,
        exit_code=SEVERITY_EXIT_CODE[final_severity],
    )


def collect_venues_snapshot(
    *,
    now: datetime | None = None,
    unit: str = DEFAULT_VENUES_UNIT,
    simulate_silence: timedelta | None = None,
    journal_since_minutes: float = DEFAULT_JOURNAL_SINCE_MINUTES,
    journalctl: str = "journalctl",
    systemctl: str = "systemctl",
) -> tuple[VenuesHealthSnapshot, dict[str, object]]:
    """Build the venues snapshot the pure evaluator sees.

    ``simulate_silence`` fabricates a hung-but-running tournament
    (telemetry frozen, service still active) for drills; live mode
    reads that unit's journal and systemctl state via the same
    bounded helpers as the main snapshot.  Unknown service state
    stays ``None`` (fail closed).
    """
    moment = _as_utc(now or datetime.now(timezone.utc))
    if simulate_silence is not None:
        snapshot = VenuesHealthSnapshot(
            now=moment,
            telemetry_last=moment - simulate_silence,
            service_active=True,
            journal_readable=True,
        )
        diagnostics: dict[str, object] = {
            "mode": "drill",
            "unit": unit,
            "simulated_silence_seconds": simulate_silence.total_seconds(),
        }
        return snapshot, diagnostics
    journal = read_journal_telemetry(
        unit=unit,
        since_minutes=journal_since_minutes,
        journalctl=journalctl,
    )
    active, service_detail = read_service_active(unit=unit, systemctl=systemctl)
    snapshot = VenuesHealthSnapshot(
        now=moment,
        telemetry_last=journal.last_telemetry,
        service_active=active,
        journal_readable=journal.readable,
    )
    diagnostics = {
        "mode": "live",
        "unit": unit,
        "journal_detail": journal.detail,
        "journal_entries_scanned": journal.entries_scanned,
        "journal_marker_hits": journal.marker_hits,
        "service_state": "unknown" if active is None else ("active" if active else "inactive"),
        "service_detail": service_detail,
    }
    return snapshot, diagnostics


# ---------------------------------------------------------------------------
# Live news pipeline monitoring (SPEC-W7-07c, opt-in --check-news)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewsHealthSnapshot:
    """One point-in-time view of the live news pipeline status file."""

    now: datetime
    status_present: bool
    status_valid: bool
    healthy_flag: bool | None
    updated_at: datetime | None
    news_jsonl_bytes: int | None = None
    errors: tuple[str, ...] = ()


def evaluate_news_health(
    snap: NewsHealthSnapshot,
    *,
    max_age: timedelta = NEWS_STATUS_MAX_AGE,
) -> HealthVerdict:
    """Pure fail-closed evaluation of the live news pipeline.

    Missing, corrupt, unhealthy, stale, or empty-``news.jsonl`` is
    ``critical`` (exit 2); a future ``updated_at`` is ``warn`` (never a
    crash). Never raises.
    """
    now = _as_utc(snap.now)
    reasons: list[str] = []
    severity: str = "ok"

    def note(reason: str, level: str) -> None:
        nonlocal severity
        if reason not in reasons:
            reasons.append(reason)
        if SEVERITY_RANK[level] > SEVERITY_RANK[severity]:
            severity = level

    if not snap.status_present:
        note("news_status_missing", "critical")
    elif not snap.status_valid:
        note("news_status_corrupt", "critical")
    else:
        if snap.healthy_flag is not True:
            note("news_pipeline_unhealthy", "critical")
        if snap.updated_at is None:
            note("news_status_stale", "critical")
        else:
            age = now - _as_utc(snap.updated_at)
            if age < timedelta(0):
                note("news_future_timestamp", "warn")
            elif age > max_age:
                note("news_status_stale", "critical")
    if snap.status_present and snap.news_jsonl_bytes is not None and snap.news_jsonl_bytes == 0:
        note("news_jsonl_empty", "critical")
    if severity == "ok":
        return HealthVerdict(healthy=True, reasons=("healthy",), severity="ok", exit_code=0)
    final_severity: Severity = "critical" if severity == "critical" else "warn"
    return HealthVerdict(
        healthy=False,
        reasons=tuple(reasons),
        severity=final_severity,
        exit_code=SEVERITY_EXIT_CODE[final_severity],
    )


def _news_jsonl_size(models: Path) -> int:
    """Size of ``news.jsonl`` for the live layout, or 0 when absent."""
    candidates = (
        models.parent / "data" / "feature_store" / "news.jsonl",
        models / "news.jsonl",
    )
    for candidate in candidates:
        try:
            if candidate.is_file():
                return int(candidate.stat().st_size)
        except OSError:
            continue
    return 0


def collect_news_snapshot(
    *,
    now: datetime | None = None,
    models_dir: Path | str = DEFAULT_MODELS_DIR,
    news_status_path: Path | str | None = None,
    simulate_silence: timedelta | None = None,
) -> tuple[NewsHealthSnapshot, dict[str, object]]:
    """Build the news snapshot the pure evaluator sees.

    ``simulate_silence`` fabricates a frozen status (drill-safe, zero
    external deps): ``updated_at`` is ``simulate_silence`` old so the
    staleness rule fires. Live mode reads ``live_news_status.json`` under
    ``models_dir`` (or ``news_status_path``) plus the ``news.jsonl`` size.
    """
    moment = _as_utc(now or datetime.now(timezone.utc))
    models = Path(models_dir)
    status_path = Path(news_status_path) if news_status_path else models / DEFAULT_NEWS_STATUS_FILE
    if simulate_silence is not None:
        snapshot = NewsHealthSnapshot(
            now=moment,
            status_present=True,
            status_valid=True,
            healthy_flag=True,
            updated_at=moment - simulate_silence,
            news_jsonl_bytes=1,
            errors=(),
        )
        diagnostics: dict[str, object] = {
            "mode": "drill",
            "news_status_path": str(status_path),
            "simulated_silence_seconds": simulate_silence.total_seconds(),
            "news_jsonl_bytes": 1,
        }
        return snapshot, diagnostics
    news_bytes = _news_jsonl_size(models)
    try:
        present = status_path.exists()
    except OSError:
        present = False
    if not present:
        snapshot = NewsHealthSnapshot(
            now=moment,
            status_present=False,
            status_valid=False,
            healthy_flag=None,
            updated_at=None,
            news_jsonl_bytes=news_bytes,
            errors=(),
        )
        return snapshot, {
            "mode": "live",
            "news_status_path": str(status_path),
            "news_jsonl_bytes": news_bytes,
            "status_present": False,
        }
    data = _load_json(status_path)
    if not isinstance(data, dict):
        snapshot = NewsHealthSnapshot(
            now=moment,
            status_present=True,
            status_valid=False,
            healthy_flag=None,
            updated_at=None,
            news_jsonl_bytes=news_bytes,
            errors=("news_status_corrupt",),
        )
        return snapshot, {
            "mode": "live",
            "news_status_path": str(status_path),
            "news_jsonl_bytes": news_bytes,
            "status_present": True,
            "status_valid": False,
        }
    updated_at = _parse_stamp(data.get("updated_at"))
    raw_errors = data.get("errors")
    errors: tuple[str, ...] = (
        tuple(str(item) for item in raw_errors if item)
        if isinstance(raw_errors, (list, tuple))
        else ()
    )
    healthy_raw = data.get("healthy")
    healthy_flag: bool | None = healthy_raw if isinstance(healthy_raw, bool) else None
    # Preserve a non-bool healthy value as unhealthy: ``None`` is not True,
    # so the evaluator fails closed exactly as it does for healthy=False.
    if healthy_raw is not None and not isinstance(healthy_raw, bool):
        healthy_flag = None
    snapshot = NewsHealthSnapshot(
        now=moment,
        status_present=True,
        status_valid=True,
        healthy_flag=healthy_flag,
        updated_at=updated_at,
        news_jsonl_bytes=news_bytes,
        errors=errors,
    )
    diagnostics = {
        "mode": "live",
        "news_status_path": str(status_path),
        "news_jsonl_bytes": news_bytes,
        "status_present": True,
        "status_valid": True,
        "healthy": healthy_raw,
        "updated_at": _iso(updated_at),
        "errors": list(errors),
        "error_count": len(errors),
    }
    return snapshot, diagnostics


# ---------------------------------------------------------------------------
# Dashboard health monitoring (SPEC-W7-07c, opt-in --check-dashboard)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DashboardHealthSnapshot:
    """One point-in-time view of the dashboard unit + HTTP health probe."""

    now: datetime
    service_active: bool | None
    http_ok: bool
    http_status: int | None = None
    http_body: str = ""
    service_state_known: bool = True


def evaluate_dashboard_health(snap: DashboardHealthSnapshot) -> HealthVerdict:
    """Pure fail-closed evaluation of the dashboard unit and HTTP probe.

    Unknown unit state, an inactive unit, or a failed / non-200 / non-``ok``
    HTTP probe is ``critical`` (exit 2). Never raises.
    """
    reasons: list[str] = []
    severity: str = "ok"

    def note(reason: str, level: str) -> None:
        nonlocal severity
        if reason not in reasons:
            reasons.append(reason)
        if SEVERITY_RANK[level] > SEVERITY_RANK[severity]:
            severity = level

    if not snap.service_state_known or snap.service_active is None:
        note("dashboard_cannot_determine_service_state", "critical")
    elif snap.service_active is False:
        note("dashboard_service_inactive", "critical")
    # ``http_ok`` is the probe's verdict; explicit status/body evidence is
    # re-checked when present so a snapshot cannot claim ok with a 500 or
    # a non-"ok" body. Defaults (None/"") are the probe's "no evidence"
    # shape and do not override an explicit ``http_ok``.
    http_evidence_ok = bool(snap.http_ok)
    if snap.http_status is not None and snap.http_status != 200:
        http_evidence_ok = False
    if snap.http_body not in ("", None) and str(snap.http_body).strip().lower() != "ok":
        http_evidence_ok = False
    if not http_evidence_ok:
        note("dashboard_health_check_failed", "critical")
    if severity == "ok":
        return HealthVerdict(healthy=True, reasons=("healthy",), severity="ok", exit_code=0)
    final_severity: Severity = "critical" if severity == "critical" else "warn"
    return HealthVerdict(
        healthy=False,
        reasons=tuple(reasons),
        severity=final_severity,
        exit_code=SEVERITY_EXIT_CODE[final_severity],
    )


def _dashboard_http_get_default(url: str, *, timeout: float) -> tuple[int | None, str]:
    """Stdlib ``urllib.request`` GET used when no ``http_get`` is injected."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "financebot-watchdog/1"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(0.1, float(timeout))) as response:  # noqa: S310 -- operator-supplied loopback health URL
            status = getattr(response, "status", None)
            if status is None:
                try:
                    status = response.getcode()  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    status = None
            raw = response.read()
    except Exception as exc:  # noqa: BLE001 -- HTTPError carries code/body evidence
        code = getattr(exc, "code", None)
        if code is None:
            raise
        try:
            raw_exc = exc.read()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            raw_exc = b""
        body_exc = raw_exc.decode("utf-8", "replace") if isinstance(raw_exc, (bytes, bytearray)) else str(raw_exc or "")
        return int(code), body_exc
    body = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    return (int(status) if status is not None else None), body


def _call_http_get(http_get: Callable[..., object], url: str, timeout: float) -> tuple[int | None, str]:
    """Call an injected ``http_get`` and normalize its return shape."""
    try:
        raw = http_get(url, timeout=timeout)
    except TypeError:
        try:
            raw = http_get(url, timeout)  # type: ignore[operator]
        except TypeError:
            raw = http_get(url)  # type: ignore[operator]
    if isinstance(raw, (list, tuple)):
        if len(raw) == 2:
            status, body = raw
        elif len(raw) >= 3:
            status, body = raw[1], raw[2]
        else:
            return None, ""
    elif isinstance(raw, dict):
        status = raw.get("status", raw.get("http_status"))
        body = raw.get("body", raw.get("text", ""))
    elif isinstance(raw, str):
        return 200, raw
    else:
        status = getattr(raw, "status", None)
        if status is None:
            status = getattr(raw, "status_code", None)
        if status is None:
            status = getattr(raw, "code", None)
        body = getattr(raw, "text", None)
        if body is None:
            body = getattr(raw, "body", None)
        if body is None:
            body = getattr(raw, "content", None)
        if body is None and hasattr(raw, "read"):
            try:
                body = raw.read()  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                body = ""
        if body is None:
            body = ""
    status_int: int | None
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_int = None
    body_str = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
    return status_int, body_str


def probe_dashboard_health(
    url: str = DEFAULT_DASHBOARD_HEALTH_URL,
    *,
    timeout: float = DEFAULT_DASHBOARD_HEALTH_TIMEOUT,
    http_get: Callable[..., object] | None = None,
) -> tuple[bool, int | None, str]:
    """Probe the dashboard health endpoint; never raises.

    Returns ``(ok, status, body)`` where ``ok`` is True only for HTTP 200
    with a body of exactly ``ok`` (case/whitespace tolerant). ``http_get``
    is injectable for 100% offline tests; the default is stdlib
    ``urllib.request``. Any timeout/exception yields ``(False, None, "")``
    (or the HTTP error code/body when the endpoint itself answered).
    """
    try:
        if http_get is None:
            status, body = _dashboard_http_get_default(url, timeout=timeout)
        else:
            status, body = _call_http_get(http_get, url, float(timeout))
    except Exception:  # noqa: BLE001 -- a probe must never crash the watchdog
        return False, None, ""
    ok = status == 200 and str(body or "").strip().lower() == "ok"
    return ok, status, str(body or "")


def collect_dashboard_snapshot(
    *,
    now: datetime | None = None,
    unit: str = DEFAULT_DASHBOARD_UNIT,
    health_url: str = DEFAULT_DASHBOARD_HEALTH_URL,
    timeout: float = DEFAULT_DASHBOARD_HEALTH_TIMEOUT,
    simulate_silence: timedelta | None = None,
    systemctl: str = "systemctl",
    http_get: Callable[..., object] | None = None,
) -> tuple[DashboardHealthSnapshot, dict[str, object]]:
    """Build the dashboard snapshot the pure evaluator sees.

    ``simulate_silence`` fabricates a hung-but-running dashboard (unit
    active, HTTP probe failing) for drills; live mode reads the unit via
    ``systemctl`` and probes ``health_url`` via :func:`probe_dashboard_health`.
    """
    moment = _as_utc(now or datetime.now(timezone.utc))
    if simulate_silence is not None:
        snapshot = DashboardHealthSnapshot(
            now=moment,
            service_active=True,
            http_ok=False,
            http_status=None,
            http_body="",
            service_state_known=True,
        )
        diagnostics: dict[str, object] = {
            "mode": "drill",
            "unit": unit,
            "health_url": health_url,
            "simulated_silence_seconds": simulate_silence.total_seconds(),
            "http_ok": False,
            "http_status": None,
        }
        return snapshot, diagnostics
    active, service_detail = read_service_active(unit=unit, systemctl=systemctl)
    http_ok, http_status, http_body = probe_dashboard_health(
        health_url, timeout=timeout, http_get=http_get
    )
    snapshot = DashboardHealthSnapshot(
        now=moment,
        service_active=active,
        http_ok=http_ok,
        http_status=http_status,
        http_body=http_body,
        service_state_known=active is not None,
    )
    diagnostics = {
        "mode": "live",
        "unit": unit,
        "health_url": health_url,
        "service_state": "unknown" if active is None else ("active" if active else "inactive"),
        "service_detail": service_detail,
        "http_ok": http_ok,
        "http_status": http_status,
        "http_body": http_body,
    }
    return snapshot, diagnostics


# ---------------------------------------------------------------------------
# Duration / window parsing
# ---------------------------------------------------------------------------

_DURATION_RE = re.compile(r"^\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[smhd]?)\s*$", re.IGNORECASE)
_DURATION_UNIT_SECONDS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_duration(text: str) -> timedelta:
    """Parse ``31m`` / ``1860s`` / ``2h`` / ``1d`` / bare seconds."""
    match = _DURATION_RE.match(str(text))
    if match is None:
        raise ValueError(f"unsupported duration {text!r}: use e.g. 30s, 31m, 2h, 1d")
    seconds = float(match.group("value")) * _DURATION_UNIT_SECONDS[(match.group("unit") or "").lower()]
    if seconds <= 0:
        raise ValueError(f"duration must be positive: {text!r}")
    return timedelta(seconds=seconds)


def _parse_clock(text: str) -> time:
    hours_text, _, minutes_text = str(text).strip().partition(":")
    try:
        hours = int(hours_text)
        minutes = int(minutes_text or 0)
    except ValueError as exc:
        raise ValueError(f"invalid clock value {text!r}: expected HH:MM") from exc
    if hours == 24 and minutes == 0:
        return time(0, 0)
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ValueError(f"invalid clock value {text!r}: expected HH:MM in 00:00-23:59")
    return time(hours, minutes)


def parse_active_window(text: str) -> tuple[time, time]:
    """Parse ``HH:MM-HH:MM`` into ``(start, end)``; ``end < start`` wraps midnight."""
    start_text, separator, end_text = str(text).strip().partition("-")
    if not separator or not start_text.strip() or not end_text.strip():
        raise ValueError(f"invalid active window {text!r}: expected e.g. 13:30-20:00")
    return (_parse_clock(start_text), _parse_clock(end_text))


# ---------------------------------------------------------------------------
# I/O helpers (each one bounded, each one failure-tolerant)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandResult:
    """Outcome of one bounded external command.  Never raises."""

    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None


def _run(argv: Sequence[str], *, timeout: float = DEFAULT_COMMAND_TIMEOUT, stdin_text: str | None = None) -> CommandResult:
    """Run ``argv`` with a hard timeout, converting every failure to ``error``.

    ``journalctl`` missing (FileNotFoundError), permission denied, a hung command
    or an OSError all land in ``error`` so callers can report "we could not see"
    instead of crashing the monitor itself.
    """
    argv = [str(item) for item in argv]
    try:
        completed = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=max(0.1, float(timeout)),
            input=stdin_text,
            check=False,
        )
    except FileNotFoundError:
        return CommandResult(None, error=f"{argv[0]} not found")
    except PermissionError as exc:
        return CommandResult(None, error=f"{argv[0]} permission denied: {exc}")
    except subprocess.TimeoutExpired:
        return CommandResult(None, error=f"{argv[0]} timed out after {timeout}s")
    except OSError as exc:  # noqa: BLE001 -- includes weird exec/format errors
        return CommandResult(None, error=f"{argv[0]} failed: {exc}")
    return CommandResult(completed.returncode, completed.stdout or "", completed.stderr or "")


@dataclass(frozen=True)
class JournalReading:
    """Result of looking for the live heartbeats in the journal.

    ``last_telemetry`` is the newest ``[telemetry]`` line (the liveness signal).
    ``broker_truth_last`` / ``market_data_last`` are *candidate* per-pass
    timestamps scraped from the same window (see ``read_journal_telemetry``);
    ``collect_snapshot`` merges them with the state-file stamps by taking the
    newer value, so a stale 24h state file cannot mask a progressing loop.
    """

    readable: bool
    last_telemetry: datetime | None
    entries_scanned: int = 0
    marker_hits: int = 0
    detail: str = ""
    broker_truth_last: datetime | None = None
    market_data_last: datetime | None = None
    broker_truth_hits: int = 0
    market_data_hits: int = 0


def _coerce_journal_text(value: object) -> str:
    """journald emits ``MESSAGE`` as str, bytes-as-int-list, or bytes."""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, (list, tuple)) and all(isinstance(item, int) for item in value):
        try:
            return bytes(value).decode("utf-8", "replace")
        except (ValueError, TypeError):
            return ""
    return ""


def _newest(current: datetime | None, candidate: datetime | None) -> datetime | None:
    """Return the later of two optional stamps (``None`` never wins)."""
    if current is None:
        return candidate
    if candidate is None:
        return current
    return candidate if candidate > current else current


def _carries_broker_truth(message: str, *, marker: str = TELEMETRY_MARKER) -> bool:
    """True when a ``[telemetry]`` line evidences a per-pass broker read."""
    if marker not in message:
        return False
    return any(token in message for token in BROKER_TRUTH_TOKENS)


def _carries_market_data(message: str) -> bool:
    """True when a ``[loop] ... price=...`` line evidences a live price read."""
    return LOOP_MARKER in message and MARKET_DATA_TOKEN in message


def _journal_timestamp(value: object) -> datetime | None:
    """Convert ``__REALTIME_TIMESTAMP`` (microseconds since epoch) to UTC."""
    if value is None:
        return None
    try:
        raw = int(_coerce_journal_text(value).strip() or "0")
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    # journald always uses microseconds; tolerate a seconds-resolution value too.
    seconds = raw / 1_000_000 if raw >= 10**11 else float(raw)
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def read_journal_telemetry(
    *,
    unit: str = DEFAULT_UNIT,
    since_minutes: float = DEFAULT_JOURNAL_SINCE_MINUTES,
    journalctl: str = "journalctl",
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    marker: str = TELEMETRY_MARKER,
) -> JournalReading:
    """Find the live per-pass heartbeats for ``unit`` in the journal.

    Three independent candidates come out of one scan of the same bounded
    window:

    * ``last_telemetry`` -- the newest ``[telemetry]`` line (liveness).
    * ``broker_truth_last`` -- the newest ``[telemetry]`` line that carries
      broker evidence (``equity=``/``positions=``/``broker_truth`` or the
      deployed ``submitted=``/``api_error_rate=`` pass summary).
    * ``market_data_last`` -- the newest ``[loop] ... price=...`` line.

    The legacy engine's ``models/bot_state.json`` only moves on the 24h breaker
    anchor, so on a pre-Wave-1 host these journal line types are the only live
    broker/market timestamps available. A line that does not evidence a channel
    (``[telemetry] pass=1``) leaves that channel untouched -- the scrape never
    invents a heartbeat.

    A journal that cannot be read (binary missing, permission denied, timeout) is
    reported as ``readable=False`` -- callers must treat that as *unknown*, never
    as healthy (SPEC-W1-13 negative case).
    """
    window_minutes = max(1, int(round(float(since_minutes))))
    argv = [
        journalctl,
        f"--unit={unit}",
        "--output=json",
        f"--since=-{window_minutes}min",
        "--no-pager",
        "--quiet",
    ]
    result = _run(argv, timeout=timeout)
    if result.error:
        return JournalReading(readable=False, last_telemetry=None, detail=result.error)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip().splitlines()
        detail = stderr[-1] if stderr else f"journalctl exit={result.returncode}"
        return JournalReading(readable=False, last_telemetry=None, detail=detail)

    last: datetime | None = None
    broker_last: datetime | None = None
    market_last: datetime | None = None
    scanned = 0
    hits = 0
    broker_hits = 0
    market_hits = 0
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, TypeError):
            continue  # journalctl can emit non-JSON diagnostics on stdout
        if not isinstance(entry, dict):
            continue
        scanned += 1
        message = _coerce_journal_text(entry.get("MESSAGE"))
        if marker not in message and LOOP_MARKER not in message:
            continue
        stamp = _journal_timestamp(entry.get("__REALTIME_TIMESTAMP"))
        if stamp is None:
            continue
        if marker in message:
            hits += 1
            last = _newest(last, stamp)
        if _carries_broker_truth(message, marker=marker):
            broker_hits += 1
            broker_last = _newest(broker_last, stamp)
        if _carries_market_data(message):
            market_hits += 1
            market_last = _newest(market_last, stamp)
    detail = (
        f"scanned={scanned} marker_hits={hits} broker_truth_hits={broker_hits} "
        f"market_data_hits={market_hits} window={window_minutes}min"
    )
    return JournalReading(
        readable=True,
        last_telemetry=last,
        entries_scanned=scanned,
        marker_hits=hits,
        detail=detail,
        broker_truth_last=broker_last,
        market_data_last=market_last,
        broker_truth_hits=broker_hits,
        market_data_hits=market_hits,
    )


_ACTIVE_STATES = frozenset({"active", "activating", "reloading", "refreshing"})
_INACTIVE_STATES = frozenset({"inactive", "failed", "deactivating", "unknown", "maintenance"})


def read_service_active(
    *,
    unit: str = DEFAULT_UNIT,
    systemctl: str = "systemctl",
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
) -> tuple[bool | None, str]:
    """Return ``(active, detail)``; ``None`` means "state could not be determined".

    ``systemctl is-active`` prints the state on stdout, which we trust over the
    exit code so that a host without a running systemd bus (unprivileged CI, a
    container) is reported as *unknown* rather than as a false "bot is down".
    """
    result = _run([systemctl, "is-active", unit], timeout=timeout)
    if result.error:
        return None, result.error
    state = (result.stdout or "").strip().splitlines()
    first = state[0].strip().lower() if state else ""
    if first in _ACTIVE_STATES:
        return True, first
    if first in _INACTIVE_STATES:
        return False, first
    stderr = (result.stderr or "").strip().splitlines()
    detail = stderr[-1] if stderr else f"exit={result.returncode} unrecognised state {first!r}"
    return None, detail


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _load_json(path: Path) -> object | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_stamp(value: object) -> datetime | None:
    """Parse an ISO-8601 heartbeat timestamp; ``None`` when absent/unusable.

    Naive timestamps are read as UTC rather than rejected: the heartbeat is
    written by our own loop, and a missing timezone must not make a healthy host
    look dead (a *stale* value still fails the age rules).
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _bot_state_heartbeat(
    path: Path, key: str, *, label: str, detail: list[str]
) -> datetime | None:
    """Read one legacy per-pass heartbeat from ``models/bot_state.json``.

    The legacy engine writes neither ``portfolio_state.json`` nor the feature
    store, so its only truthful per-pass signals are the keys
    ``src/execution._record_watchdog_heartbeat`` stamps on every pass. The parsed
    key wins; when the key is absent/unparseable the file mtime is used instead,
    because the legacy loop atomically rewrites this file every pass too (a hung
    bot writes nothing, so a fresh mtime cannot be a false heartbeat, while a
    stale one still pages).

    Returns ``None`` when the file is absent or gives no usable timestamp -- the
    caller must then keep reporting the artifact as missing, never invent one.
    """
    try:
        present = path.exists()
    except OSError:  # pragma: no cover - defensive: broken path component
        present = False
    if not present:
        return None

    data = _load_json(path)
    source = f"{path}:{key}"
    stamp = _parse_stamp(data.get(key)) if isinstance(data, dict) else None
    if stamp is None:
        stamp = _mtime(path)
        source = f"{path}:mtime"
    if stamp is None:
        return None
    detail.append(f"{label}={source}")
    return stamp


def _has_open_lots(value: object) -> bool:
    """True when a lot container holds at least one lot with positive quantity.

    Persisted shapes (``src/fifo.py`` / ``inventory_state.json``)::

        {"AAPL": [[1.5, 190.0], ...]}        # inventory_state.json
        {"fifo": {"AAPL": [[1.5, 190.0]]}}   # portfolio_state.json

    Malformed lots fail closed (treated as open) -- the consequence is at worst an
    extra warning, never a missed stale-data alarm.
    """
    if isinstance(value, dict):
        return any(
            _has_open_lots(item)
            for key, item in value.items()
            if not (isinstance(key, str) and key in _BOOKKEEPING_KEYS)
        )
    if isinstance(value, (list, tuple)):
        if not value:
            return False
        if all(isinstance(lot, (list, tuple)) for lot in value):
            total = 0.0
            for lot in value:
                if lot and _is_number(lot[0]):
                    total += float(lot[0])
                else:
                    return True
            return total > _EPS_QTY
        first = value[0]
        if _is_number(first):
            return float(first) > _EPS_QTY
        return True
    return False


def _mapping_has_positions(mapping: dict) -> bool:
    for key, value in mapping.items():
        if not isinstance(key, str) or key in _BOOKKEEPING_KEYS:
            continue
        symbol_like = key[:1].isupper() or any(sep in key for sep in ("/", ".", ":", "-"))
        if symbol_like and _has_open_lots(value):
            return True
    return False


def detect_positions_open(paths: Iterable[Path | str]) -> tuple[bool | None, str]:
    """Return ``(positions_open, source)`` from persisted inventory/portfolio state.

    Three outcomes, and the distinction is the point of SPEC-W1-13:

    ``True``
        a readable artifact proves at least one open lot.
    ``False``
        the artifacts that exist are readable and prove the book is flat (or no
        artifact exists at all -- a host that has never traded is not corrupt).
    ``None``
        a present artifact cannot be read or parsed. Exposure is **unknown**
        (source ``"unknown:<file>"``), and the watchdog must never downgrade that
        to "flat": if the unreadable file is the authoritative book
        (``models/portfolio_state.json`` for the dual engine) a flat sibling is
        not evidence of anything.

    An unreadable artifact therefore wins over a readable flat sibling, while a
    proven-open lot anywhere wins over everything (exposure is exposure).
    """
    flat_source: str | None = None
    corrupt_source: str | None = None
    for raw_path in paths:
        path = Path(raw_path)
        try:
            present = path.exists()
        except OSError:  # pragma: no cover - defensive: broken path component
            present = False
        if not present:
            continue
        data = _load_json(path)
        if not isinstance(data, dict):
            if corrupt_source is None:
                corrupt_source = path.name
            continue
        fifo = data.get("fifo")
        if isinstance(fifo, dict) and _mapping_has_positions(fifo):
            return True, f"{path.name}:fifo"
        if _mapping_has_positions(data):
            return True, path.name
        if flat_source is None:
            flat_source = path.name
    if corrupt_source is not None:
        return None, f"unknown:{corrupt_source}"
    if flat_source is not None:
        return False, flat_source
    return False, "absent"


@dataclass(frozen=True)
class StateReading:
    """Freshness of the persisted broker-truth / market-data artifacts."""

    broker_truth_last: datetime | None
    market_data_last: datetime | None
    positions_open: bool | None
    positions_source: str = "unknown"
    detail: tuple[str, ...] = ()


def read_state_files(
    *,
    models_dir: Path | str = DEFAULT_MODELS_DIR,
    broker_truth_path: Path | str | None = None,
    market_data_paths: Sequence[Path | str] | None = None,
) -> StateReading:
    """Read artifact mtimes that stand in for broker truth and market data."""
    models = Path(models_dir)
    detail: list[str] = []

    broker_candidates = (
        [Path(broker_truth_path)]
        if broker_truth_path
        else [models / DEFAULT_BROKER_TRUTH_FILE, models / ACCOUNT_LEDGER_FILE]
    )
    broker_truth_last: datetime | None = None
    for candidate in broker_candidates:
        stamp = _mtime(candidate)
        if stamp is not None:
            broker_truth_last = stamp
            detail.append(f"broker_truth={candidate}")
            break
    if broker_truth_last is None and broker_truth_path is None:
        # SPEC-W7-07c: scoped ledgers (``account_ledger.{mode}-<id>.db``) are
        # the real broker truth when the unscoped artifacts are absent.
        try:
            scoped_candidates = sorted(models.glob("account_ledger.*.db"))
        except OSError:
            scoped_candidates = []
        best_stamp: datetime | None = None
        best_path: Path | None = None
        for candidate in scoped_candidates:
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            stamp = _mtime(candidate)
            if stamp is not None and (best_stamp is None or stamp > best_stamp):
                best_stamp = stamp
                best_path = candidate
        if best_stamp is not None and best_path is not None:
            broker_truth_last = best_stamp
            detail.append(f"broker_truth={best_path}")
    if broker_truth_last is None and broker_truth_path is None:
        # SPEC-W1-13: a legacy host has no ``portfolio_state.json``; its
        # per-pass heartbeat in ``bot_state.json`` is the real broker truth.
        broker_truth_last = _bot_state_heartbeat(
            models / DEFAULT_BOT_STATE_FILE,
            BOT_STATE_BROKER_KEY,
            label="broker_truth",
            detail=detail,
        )

    market_candidates = [Path(item) for item in (market_data_paths or DEFAULT_MARKET_DATA_PATHS)]
    market_data_last: datetime | None = None
    for candidate in market_candidates:
        stamp = _mtime(candidate)
        if stamp is not None:
            market_data_last = stamp
            detail.append(f"market_data={candidate}")
            break
    if market_data_last is None and market_data_paths is None:
        # Same fallback for market data: a legacy host writes no feature store.
        market_data_last = _bot_state_heartbeat(
            models / DEFAULT_BOT_STATE_FILE,
            BOT_STATE_MARKET_KEY,
            label="market_data",
            detail=detail,
        )

    position_paths: list[Path] = [models / DEFAULT_INVENTORY_FILE, models / DEFAULT_BROKER_TRUTH_FILE]
    if broker_truth_path:
        position_paths.insert(0, Path(broker_truth_path))
    positions_open, positions_source = detect_positions_open(position_paths)
    detail.append(f"positions_source={positions_source}")

    return StateReading(
        broker_truth_last=broker_truth_last,
        market_data_last=market_data_last,
        positions_open=positions_open,
        positions_source=positions_source,
        detail=tuple(detail),
    )


# ---------------------------------------------------------------------------
# Snapshot collection (the only place the rules meet the world)
# ---------------------------------------------------------------------------


def collect_snapshot(
    *,
    now: datetime | None = None,
    unit: str = DEFAULT_UNIT,
    models_dir: Path | str = DEFAULT_MODELS_DIR,
    broker_truth_path: Path | str | None = None,
    market_data_paths: Sequence[Path | str] | None = None,
    simulate_silence: timedelta | None = None,
    journal_since_minutes: float = DEFAULT_JOURNAL_SINCE_MINUTES,
    journalctl: str = "journalctl",
    systemctl: str = "systemctl",
) -> tuple[HealthSnapshot, dict[str, object]]:
    """Build the snapshot the rules see, plus a diagnostics dict for the log line.

    ``simulate_silence`` is the drill mode: it fabricates a *hung but running*
    process (every signal frozen ``simulate_silence`` ago, service still active)
    without touching journalctl or systemctl, so the documented exercise
    ``watchdog.py --once --simulate-silence 31m`` runs on any machine.
    """
    moment = _as_utc(now or datetime.now(timezone.utc))
    state = read_state_files(
        models_dir=models_dir,
        broker_truth_path=broker_truth_path,
        market_data_paths=market_data_paths,
    )

    if simulate_silence is not None:
        silent_since = moment - simulate_silence
        snapshot = HealthSnapshot(
            now=moment,
            telemetry_last=silent_since,
            broker_truth_last=silent_since,
            market_data_last=silent_since,
            # The October failure mode: the process is up, it just stopped
            # making progress, so `Restart=on-failure` never fired.
            service_active=True,
            positions_open=state.positions_open,
            journal_readable=True,
        )
        diagnostics: dict[str, object] = {
            "mode": "drill",
            "simulated_silence_seconds": simulate_silence.total_seconds(),
            "positions_source": state.positions_source,
            "state_detail": list(state.detail),
        }
        return snapshot, diagnostics

    journal = read_journal_telemetry(
        unit=unit,
        since_minutes=journal_since_minutes,
        journalctl=journalctl,
    )
    active, service_detail = read_service_active(unit=unit, systemctl=systemctl)
    # SPEC-W1-13: the monitored unit's own journal lines are per-pass evidence.
    # Take the newer of state file and journal for each channel: a legacy host
    # whose ``bot_state.json`` only moves once a day then reads as alive instead
    # of ``stale_broker_truth``, while a silent bot still ages out (the journal
    # has no fresh line to offer) and the scrape can never make a channel staler.
    broker_truth_last = _newest(state.broker_truth_last, journal.broker_truth_last)
    market_data_last = _newest(state.market_data_last, journal.market_data_last)
    snapshot = HealthSnapshot(
        now=moment,
        telemetry_last=journal.last_telemetry,
        broker_truth_last=broker_truth_last,
        market_data_last=market_data_last,
        # Undeterminable service state stays ``None`` (fail closed): the verdict
        # becomes ``critical/cannot_determine_service_state`` instead of the old
        # silent assumption that an unreadable unit is active.
        service_active=active,
        positions_open=state.positions_open,
        journal_readable=journal.readable,
    )
    diagnostics = {
        "mode": "live",
        "journal_detail": journal.detail,
        "journal_entries_scanned": journal.entries_scanned,
        "journal_marker_hits": journal.marker_hits,
        "journal_broker_truth_hits": journal.broker_truth_hits,
        "journal_market_data_hits": journal.market_data_hits,
        "journal_broker_truth_last": _iso(journal.broker_truth_last),
        "journal_market_data_last": _iso(journal.market_data_last),
        "state_broker_truth_last": _iso(state.broker_truth_last),
        "state_market_data_last": _iso(state.market_data_last),
        "service_state": "unknown" if active is None else ("active" if active else "inactive"),
        "service_detail": service_detail,
        "positions_source": state.positions_source,
        "state_detail": list(state.detail),
    }
    return snapshot, diagnostics


# ---------------------------------------------------------------------------
# Alerting (journal first, webhook optional, never blocking)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JournalWrite:
    ok: bool
    channel: str
    detail: str = ""


@dataclass(frozen=True)
class AlertResult:
    journal_written: bool
    journal_channel: str
    webhook_attempted: bool = False
    webhook_ok: bool | None = None
    detail: tuple[str, ...] = ()


def _journal_line(line: str, *, tag: str = WATCHDOG_TAG, priority: str = "err", timeout: float = DEFAULT_WEBHOOK_TIMEOUT) -> JournalWrite:
    """Write one structured line to the journal; fall back to stderr.

    ``systemd-cat`` is used when present (it stamps the entry with the alert tag
    even when the caller is not a unit).  When it is missing or fails we print to
    stderr, which the installed unit already routes to journald
    (``StandardError=journal``), so the alert is never lost (invariant I6).
    """
    result = _run(["systemd-cat", "-t", tag, "-p", priority], timeout=timeout, stdin_text=line + "\n")
    if result.error is None and result.returncode == 0:
        return JournalWrite(True, "systemd-cat")
    reason = result.error or f"systemd-cat exit={result.returncode}"
    print(line, file=sys.stderr, flush=True)
    return JournalWrite(True, "stderr", reason)


def _tri_state(value: bool | None) -> str:
    """Render a tri-state signal for the journal line (``None`` is never blank)."""
    return "unknown" if value is None else str(bool(value))


def _alert_message(verdict: HealthVerdict, *, unit: str, snapshot: HealthSnapshot | None) -> str:
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    reasons = ",".join(verdict.reasons) or "healthy"
    parts = [
        f"[ALERT] unit={unit}",
        "source=financebot-watchdog",
        f"severity={verdict.severity}",
        f"reasons={reasons}",
        f"exit_code={verdict.exit_code}",
        f"at={stamp}",
    ]
    if snapshot is not None:
        parts.append(f"journal_readable={snapshot.journal_readable}")
        parts.append(f"service_active={_tri_state(snapshot.service_active)}")
        parts.append(f"positions_open={_tri_state(snapshot.positions_open)}")
        for name in ("telemetry_last", "broker_truth_last", "market_data_last"):
            stamp_value = getattr(snapshot, name)
            parts.append(f"{name}={stamp_value.isoformat() if stamp_value else 'none'}")
    return " ".join(parts)


def _post_webhook(url: str, payload: str, timeout: float) -> None:
    """POST the alert JSON; raises on any failure (bounded by ``timeout``)."""
    request = urllib.request.Request(
        url,
        data=payload.encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "financebot-watchdog/1"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=max(0.1, float(timeout))) as response:  # noqa: S310 -- operator-supplied https/webhook URL
        response.read()


def send_alert(
    verdict: HealthVerdict,
    *,
    snapshot: HealthSnapshot | None = None,
    unit: str = DEFAULT_UNIT,
    webhook: str | None = None,
    webhook_timeout: float = DEFAULT_WEBHOOK_TIMEOUT,
    journal_writer: Callable[[str], bool] | None = None,
    tag: str = WATCHDOG_TAG,
) -> AlertResult:
    """Emit the alert of record (journal) and optionally the webhook.

    This function never raises and never blocks longer than
    ``webhook_timeout``: a slow or broken webhook cannot change the verdict or
    the process exit code (SPEC-W1-13 negative case: "alert webhook timeout =>
    journal alert still written, exit code unchanged, no infinite retry").
    """
    message = _alert_message(verdict, unit=unit, snapshot=snapshot)
    detail: list[str] = []

    channel = "injected"
    journal_written = False
    if journal_writer is not None:
        try:
            journal_written = bool(journal_writer(message))
        except Exception as exc:  # noqa: BLE001 -- alerting must never bubble
            detail.append(f"journal_writer_failed: {type(exc).__name__}: {exc}")
    else:
        try:
            written = _journal_line(message, tag=tag, priority="err" if verdict.severity == "critical" else "warning")
            journal_written = written.ok
            channel = written.channel
            if written.detail:
                detail.append(f"journal_{written.channel}: {written.detail}")
        except Exception as exc:  # noqa: BLE001
            detail.append(f"journal_write_failed: {type(exc).__name__}: {exc}")

    webhook_attempted = False
    webhook_ok: bool | None = None
    if webhook:
        webhook_attempted = True
        payload = json.dumps(
            {
                "source": WATCHDOG_TAG,
                "unit": unit,
                "severity": verdict.severity,
                "reasons": list(verdict.reasons),
                "exit_code": verdict.exit_code,
                "text": message,
            },
            sort_keys=True,
        )
        try:
            _post_webhook(webhook, payload, webhook_timeout)
            webhook_ok = True
        except Exception as exc:  # noqa: BLE001 -- timeout/HTTP/DNS/URL errors
            webhook_ok = False
            detail.append(f"webhook_failed: {type(exc).__name__}: {exc}")

    return AlertResult(
        journal_written=journal_written,
        journal_channel=channel,
        webhook_attempted=webhook_attempted,
        webhook_ok=webhook_ok,
        detail=tuple(detail),
    )


def trigger_systemd_alert(
    *,
    target: str = DEFAULT_ALERT_UNIT,
    systemctl: str = "systemctl",
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
) -> bool:
    """Start the alert unit (idempotent); a failure is reported, never fatal.

    ``OnFailure=financebot-alert@%n.service`` on the watchdog unit is the primary
    path (it fires because a critical verdict exits 2).  This is the secondary
    belt documented in the spec: it also wakes the alert unit when the run itself
    "succeeds" from systemd's point of view, and works without extra privileges
    on hosts where the operator granted ``systemctl start`` to the bot user.
    """
    result = _run([systemctl, "start", target], timeout=timeout)
    if result.error is None and result.returncode == 0:
        return True
    reason = result.error or f"exit={result.returncode}"
    stderr = (result.stderr or "").strip().splitlines()
    if stderr:
        reason = f"{reason}: {stderr[-1]}"
    print(f"[watchdog] systemd alert trigger for {target} failed ({reason})", file=sys.stderr)
    return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _env_paths() -> list[str]:
    raw = _env("FINANCEBOT_WATCHDOG_MARKET_DATA_PATH")
    return [item for item in raw.split(os.pathsep) if item] if raw else []


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watchdog.py",
        description=(
            "financeBot dead-man's-switch (SPEC-W1-13). Evaluates the bot's "
            "observable signals once and exits 0 (ok) / 1 (warn) / 2 (critical)."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Evaluate once and exit (the only supported mode; the systemd timer is the loop).",
    )
    parser.add_argument(
        "--simulate-silence",
        metavar="DURATION",
        type=parse_duration,
        default=None,
        help="Drill: pretend every signal is DURATION old, e.g. 31m / 1860s / 2h.",
    )
    parser.add_argument("--unit", default=_env("FINANCEBOT_WATCHDOG_UNIT", DEFAULT_UNIT), help="Bot systemd unit to inspect.")
    parser.add_argument(
        "--venues-unit",
        default=_env("FINANCEBOT_WATCHDOG_VENUES_UNIT", DEFAULT_VENUES_UNIT),
        help="Venues tournament systemd unit to inspect when --check-venues is set.",
    )
    parser.add_argument(
        "--check-venues",
        action="store_true",
        default=os.environ.get("FINANCEBOT_WATCHDOG_CHECK_VENUES", "").strip().lower() == "true",
        help="Also monitor the venues tournament unit (SPEC-W7-06); default off (single-unit behavior unchanged).",
    )
    parser.add_argument(
        "--check-news",
        action="store_true",
        default=os.environ.get("FINANCEBOT_WATCHDOG_CHECK_NEWS", "").strip().lower() == "true",
        help="Also monitor the live news pipeline (SPEC-W7-07c); default off (single-unit behavior unchanged).",
    )
    parser.add_argument(
        "--news-status-path",
        default=_env("FINANCEBOT_WATCHDOG_NEWS_STATUS_PATH"),
        help="Path to live_news_status.json (default: <models-dir>/live_news_status.json).",
    )
    parser.add_argument(
        "--news-max-age",
        type=parse_duration,
        default=NEWS_STATUS_MAX_AGE,
        help="Max age of the news status before critical (default 30m).",
    )
    parser.add_argument(
        "--check-dashboard",
        action="store_true",
        default=os.environ.get("FINANCEBOT_WATCHDOG_CHECK_DASHBOARD", "").strip().lower() == "true",
        help="Also monitor the dashboard unit + HTTP health (SPEC-W7-07c); default off (single-unit behavior unchanged).",
    )
    parser.add_argument(
        "--dashboard-unit",
        default=_env("FINANCEBOT_WATCHDOG_DASHBOARD_UNIT", DEFAULT_DASHBOARD_UNIT),
        help="Dashboard systemd unit to inspect when --check-dashboard is set.",
    )
    parser.add_argument(
        "--dashboard-health-url",
        default=_env("FINANCEBOT_WATCHDOG_DASHBOARD_HEALTH_URL", DEFAULT_DASHBOARD_HEALTH_URL),
        help="Dashboard HTTP health URL to probe when --check-dashboard is set.",
    )
    parser.add_argument(
        "--dashboard-timeout",
        type=float,
        default=DEFAULT_DASHBOARD_HEALTH_TIMEOUT,
        help="Dashboard HTTP probe timeout in seconds (default 5).",
    )
    parser.add_argument(
        "--venues-telemetry-max-age",
        type=parse_duration,
        default=VENUES_TELEMETRY_MAX_AGE,
        help="Max age of the venues [telemetry] heartbeat before critical (default 30m).",
    )
    parser.add_argument(
        "--models-dir",
        default=_env("FINANCEBOT_WATCHDOG_MODELS_DIR", str(DEFAULT_MODELS_DIR)),
        help="Directory holding portfolio/inventory state (default: <repo>/models).",
    )
    parser.add_argument(
        "--broker-truth-path",
        default=_env("FINANCEBOT_WATCHDOG_BROKER_TRUTH_PATH"),
        help="Artifact whose mtime is the broker-truth heartbeat.",
    )
    parser.add_argument(
        "--market-data-path",
        action="append",
        default=list(_env_paths()) or None,
        help="Artifact whose mtime is the market-data heartbeat (repeatable).",
    )
    parser.add_argument(
        "--journal-since",
        dest="journal_since_minutes",
        type=lambda text: parse_duration(text).total_seconds() / 60.0,
        default=_env("FINANCEBOT_WATCHDOG_JOURNAL_SINCE", None) or DEFAULT_JOURNAL_SINCE_MINUTES,
        help="How far back to scan the journal for the [telemetry] heartbeat (default 240m).",
    )
    parser.add_argument(
        "--active-window",
        default=_env("FINANCEBOT_WATCHDOG_ACTIVE_WINDOW"),
        type=parse_active_window,
        help="UTC trading window HH:MM-HH:MM; outside it the verdict is ok (default: 24/7).",
    )
    parser.add_argument(
        "--telemetry-max-age",
        type=parse_duration,
        default=TELEMETRY_MAX_AGE,
        help="Max age of the [telemetry] heartbeat before critical (default 30m).",
    )
    parser.add_argument(
        "--broker-max-age",
        type=parse_duration,
        default=BROKER_MAX_AGE,
        help="Max age of broker truth before critical (default 15m).",
    )
    parser.add_argument(
        "--data-max-age",
        type=parse_duration,
        default=DATA_MAX_AGE,
        help="Max age of market data before warn (default 15m).",
    )
    parser.add_argument(
        "--data-critical-age-with-positions",
        type=parse_duration,
        default=DATA_CRITICAL_AGE_WITH_POSITIONS,
        help="Market-data age that is critical while holding positions (default 60m).",
    )
    parser.add_argument(
        "--webhook",
        default=_env("FINANCEBOT_ALERT_WEBHOOK"),
        help="Optional webhook URL (default: $FINANCEBOT_ALERT_WEBHOOK).",
    )
    parser.add_argument(
        "--webhook-timeout",
        type=float,
        default=DEFAULT_WEBHOOK_TIMEOUT,
        help="Hard webhook timeout in seconds (default 5); never changes the exit code.",
    )
    parser.add_argument(
        "--trigger-systemd-alert",
        action="store_true",
        help="On critical, also run `systemctl start financebot-alert@watchdog.service`.",
    )
    parser.add_argument(
        "--no-alert",
        action="store_true",
        help="Evaluate and print the verdict without emitting an alert.",
    )
    parser.add_argument("--journalctl", default=_env("FINANCEBOT_JOURNALCTL", "journalctl"))
    parser.add_argument("--systemctl", default=_env("FINANCEBOT_SYSTEMCTL", "systemctl"))
    return parser


def _iso(value: datetime | None) -> str | None:
    return None if value is None else _as_utc(value).isoformat()


def _snapshot_payload(snapshot: HealthSnapshot) -> dict[str, object]:
    return {
        "now": _iso(snapshot.now),
        "telemetry_last": _iso(snapshot.telemetry_last),
        "broker_truth_last": _iso(snapshot.broker_truth_last),
        "market_data_last": _iso(snapshot.market_data_last),
        "service_active": snapshot.service_active,
        "service_state_known": snapshot.service_state_known,
        "positions_open": snapshot.positions_open,
        "journal_readable": snapshot.journal_readable,
    }


def _emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload, sort_keys=True, default=str), flush=True)


def _venues_snapshot_payload(snapshot: VenuesHealthSnapshot | None) -> dict[str, object] | None:
    if snapshot is None:
        return None
    return {
        "now": _iso(snapshot.now),
        "telemetry_last": _iso(snapshot.telemetry_last),
        "service_active": snapshot.service_active,
        "service_state_known": snapshot.service_state_known,
        "journal_readable": snapshot.journal_readable,
    }


def _news_snapshot_payload(snapshot: NewsHealthSnapshot | None) -> dict[str, object] | None:
    if snapshot is None:
        return None
    return {
        "now": _iso(snapshot.now),
        "status_present": snapshot.status_present,
        "status_valid": snapshot.status_valid,
        "healthy_flag": snapshot.healthy_flag,
        "updated_at": _iso(snapshot.updated_at),
        "news_jsonl_bytes": snapshot.news_jsonl_bytes,
        "errors": list(snapshot.errors),
    }


def _dashboard_snapshot_payload(snapshot: DashboardHealthSnapshot | None) -> dict[str, object] | None:
    if snapshot is None:
        return None
    return {
        "now": _iso(snapshot.now),
        "service_active": snapshot.service_active,
        "service_state_known": snapshot.service_state_known,
        "http_ok": snapshot.http_ok,
        "http_status": snapshot.http_status,
        "http_body": snapshot.http_body,
    }


def _run_once(args: argparse.Namespace) -> int:
    unit = str(args.unit)
    simulate_silence = args.simulate_silence
    active_window = args.active_window
    if simulate_silence is not None and active_window is not None:
        # A drill must be observable: honouring the window here would let the
        # exercise pass with `outside_window` and prove nothing.
        print("[watchdog] --simulate-silence ignores --active-window (drill mode)", file=sys.stderr)
        active_window = None

    snapshot, diagnostics = collect_snapshot(
        unit=unit,
        models_dir=args.models_dir,
        broker_truth_path=args.broker_truth_path,
        market_data_paths=args.market_data_path,
        simulate_silence=simulate_silence,
        journal_since_minutes=float(args.journal_since_minutes),
        journalctl=args.journalctl,
        systemctl=args.systemctl,
    )
    verdict = evaluate_health(
        snapshot,
        telemetry_max_age=args.telemetry_max_age,
        broker_max_age=args.broker_max_age,
        data_max_age=args.data_max_age,
        data_critical_age_with_positions=args.data_critical_age_with_positions,
        active_window=active_window,
    )

    # SPEC-W7-06 / SPEC-W7-07c: opt-in venues/news/dashboard monitoring.
    # Disabled by default so the single-unit verdict, payload reasons and
    # exit code are byte-identical to the SPEC-W1-13 behavior tested by
    # tests/test_watchdog.py. Enabled checks merge into the top-level
    # verdict (worst severity wins) and their own JSON blocks.
    check_venues = bool(getattr(args, "check_venues", False))
    venues_snapshot: VenuesHealthSnapshot | None = None
    venues_verdict: HealthVerdict | None = None
    venues_diagnostics: dict[str, object] | None = None
    if check_venues:
        venues_unit = str(getattr(args, "venues_unit", DEFAULT_VENUES_UNIT))
        venues_snapshot, venues_diagnostics = collect_venues_snapshot(
            unit=venues_unit,
            simulate_silence=simulate_silence,
            journal_since_minutes=float(args.journal_since_minutes),
            journalctl=args.journalctl,
            systemctl=args.systemctl,
        )
        venues_verdict = evaluate_venues_health(
            venues_snapshot,
            telemetry_max_age=getattr(args, "venues_telemetry_max_age", VENUES_TELEMETRY_MAX_AGE),
        )

    check_news = bool(getattr(args, "check_news", False))
    news_snapshot: NewsHealthSnapshot | None = None
    news_verdict: HealthVerdict | None = None
    news_diagnostics: dict[str, object] | None = None
    if check_news:
        news_snapshot, news_diagnostics = collect_news_snapshot(
            models_dir=args.models_dir,
            news_status_path=getattr(args, "news_status_path", None),
            simulate_silence=simulate_silence,
        )
        news_verdict = evaluate_news_health(
            news_snapshot,
            max_age=getattr(args, "news_max_age", NEWS_STATUS_MAX_AGE),
        )

    check_dashboard = bool(getattr(args, "check_dashboard", False))
    dashboard_snapshot: DashboardHealthSnapshot | None = None
    dashboard_verdict: HealthVerdict | None = None
    dashboard_diagnostics: dict[str, object] | None = None
    if check_dashboard:
        dashboard_snapshot, dashboard_diagnostics = collect_dashboard_snapshot(
            unit=str(getattr(args, "dashboard_unit", DEFAULT_DASHBOARD_UNIT)),
            health_url=str(getattr(args, "dashboard_health_url", DEFAULT_DASHBOARD_HEALTH_URL)),
            timeout=float(getattr(args, "dashboard_timeout", DEFAULT_DASHBOARD_HEALTH_TIMEOUT)),
            simulate_silence=simulate_silence,
            systemctl=args.systemctl,
        )
        dashboard_verdict = evaluate_dashboard_health(dashboard_snapshot)

    extra_verdicts = [
        item
        for item in (venues_verdict, news_verdict, dashboard_verdict)
        if item is not None
    ]
    if extra_verdicts:
        merged_reasons: list[str] = []
        for reason in list(verdict.reasons) + [
            reason for item in extra_verdicts for reason in item.reasons
        ]:
            if reason == "healthy":
                continue
            if reason not in merged_reasons:
                merged_reasons.append(reason)
        merged_severity = verdict.severity
        for item in extra_verdicts:
            if SEVERITY_RANK[item.severity] > SEVERITY_RANK[merged_severity]:
                merged_severity = item.severity
        merged_severity_typed: Severity = merged_severity  # type: ignore[assignment]
        verdict = HealthVerdict(
            healthy=merged_severity_typed == "ok",
            reasons=tuple(merged_reasons) or ("healthy",),
            severity=merged_severity_typed,
            exit_code=SEVERITY_EXIT_CODE[merged_severity_typed],
        )

    alert_payload: dict[str, object] | None = None
    if verdict.severity != "ok" and not args.no_alert:
        alert = send_alert(
            verdict,
            snapshot=snapshot,
            unit=unit,
            webhook=args.webhook,
            webhook_timeout=args.webhook_timeout,
        )
        alert_payload = {
            "journal_written": alert.journal_written,
            "journal_channel": alert.journal_channel,
            "webhook_attempted": alert.webhook_attempted,
            "webhook_ok": alert.webhook_ok,
            "detail": list(alert.detail),
        }

    systemd_alert_triggered: bool | None = None
    if verdict.severity == "critical" and args.trigger_systemd_alert:
        systemd_alert_triggered = trigger_systemd_alert(systemctl=args.systemctl)

    _emit(
        {
            "event": "watchdog_verdict",
            "unit": unit,
            "severity": verdict.severity,
            "healthy": verdict.healthy,
            "reasons": list(verdict.reasons),
            "exit_code": verdict.exit_code,
            "snapshot": _snapshot_payload(snapshot),
            "diagnostics": diagnostics,
            "alert": alert_payload,
            "systemd_alert_triggered": systemd_alert_triggered,
            "venues": None
            if venues_verdict is None
            else {
                "unit": str(getattr(args, "venues_unit", DEFAULT_VENUES_UNIT)),
                "severity": venues_verdict.severity,
                "healthy": venues_verdict.healthy,
                "reasons": list(venues_verdict.reasons),
                "exit_code": venues_verdict.exit_code,
                "snapshot": _venues_snapshot_payload(venues_snapshot),
                "diagnostics": venues_diagnostics,
            },
            "news": None
            if news_verdict is None
            else {
                "severity": news_verdict.severity,
                "healthy": news_verdict.healthy,
                "reasons": list(news_verdict.reasons),
                "exit_code": news_verdict.exit_code,
                "snapshot": _news_snapshot_payload(news_snapshot),
                "diagnostics": news_diagnostics,
            },
            "dashboard": None
            if dashboard_verdict is None
            else {
                "unit": str(getattr(args, "dashboard_unit", DEFAULT_DASHBOARD_UNIT)),
                "severity": dashboard_verdict.severity,
                "healthy": dashboard_verdict.healthy,
                "reasons": list(dashboard_verdict.reasons),
                "exit_code": dashboard_verdict.exit_code,
                "snapshot": _dashboard_snapshot_payload(dashboard_snapshot),
                "diagnostics": dashboard_diagnostics,
            },
            "thresholds": {
                "telemetry_max_age_seconds": args.telemetry_max_age.total_seconds(),
                "broker_max_age_seconds": args.broker_max_age.total_seconds(),
                "data_max_age_seconds": args.data_max_age.total_seconds(),
                "data_critical_age_with_positions_seconds": args.data_critical_age_with_positions.total_seconds(),
                "news_max_age_seconds": getattr(args, "news_max_age", NEWS_STATUS_MAX_AGE).total_seconds(),
                "active_window": None
                if active_window is None
                else [active_window[0].isoformat(), active_window[1].isoformat()],
            },
        }
    )
    return verdict.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint: always returns an exit code, never raises."""
    args = build_parser().parse_args(argv)
    try:
        return _run_once(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 -- a monitor that crashes is blind
        print(f"[watchdog] internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc()
        _emit(
            {
                "event": "watchdog_error",
                "severity": "critical",
                "healthy": False,
                "reasons": ["watchdog_error"],
                "exit_code": SEVERITY_EXIT_CODE["critical"],
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        return SEVERITY_EXIT_CODE["critical"]


if __name__ == "__main__":
    sys.exit(main())
