"""SPEC-W1-13 -- zero-blind-spot operations: dead-man's switch, OnFailure=,
persistent journald.

Required tests (spec table):

* ``::test_missing_telemetry_critical``            -- 31 min => critical, exit 2
* ``::test_fresh_telemetry_ok``                    -- 2 min => ok, exit 0
* ``::test_outside_active_window_is_ok``           -- windowed equity mode => ok
* ``::test_stale_broker_truth_critical``           -- 16 min => critical
* ``::test_stale_market_data_warn_vs_critical_with_positions``
* ``::test_service_inactive_critical``             -- inactive + in-window
* ``::test_future_timestamp_warn``                 -- now + 1h => warn
* ``::test_unit_files_contain_required_directives``
* ``::test_journald_dropin_has_persistent_storage_and_cap``

Negative / adversarial (spec "Negative / adversarial" section):

* journalctl unavailable / permission denied => ``critical`` (``cannot_read_journal``)
* alert webhook timeout => journal alert still written, exit code unchanged
* CLI ``--once --simulate-silence 31m`` => exit code 2

Reviewer-audit fail-closed cases (SPEC-W1-13 gaps):

* ``::test_unknown_service_state_is_critical``                     -- ``systemctl``
  unavailable/timeout => ``critical/cannot_determine_service_state``, exit 2
* ``::test_missing_market_data_warns_when_flat_and_critical_with_positions``
* ``::test_unreadable_position_state_reports_unknown_exposure_and_escalates``
* ``::test_journal_telemetry_equity_and_loop_price_lines_supply_live_legacy_timestamps``
  -- the live pre-Wave-1 host journals its broker/market heartbeats every pass
  while ``models/bot_state.json`` only moves once a day; those journal lines must
  freshen both channels instead of paging ``stale_broker_truth``/``stale_market_data``

Documentation contract (SPEC-W1-12 reviewer audit):

* ``::test_ops_docs_keep_the_goal_and_fail_closed_contracts``

Nothing here touches the network or a live broker: subprocesses are injected via
``watchdog._run`` and the webhook via ``watchdog._post_webhook`` (``tests/conftest.py``
also blocks non-loopback sockets process-wide).
"""

from __future__ import annotations

import configparser
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEPLOY = PROJECT_ROOT / "deploy"
WATCHDOG_PATH = PROJECT_ROOT / "ops" / "watchdog.py"


def _load_watchdog_module():
    """Load ops/watchdog.py without requiring ops/ to be a package on sys.path."""
    spec = importlib.util.spec_from_file_location("financebot_watchdog", WATCHDOG_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Register before exec so dataclasses/typing can resolve the module namespace.
    sys.modules["financebot_watchdog"] = module
    spec.loader.exec_module(module)
    return module


watchdog = _load_watchdog_module()

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _snap(**overrides) -> "watchdog.HealthSnapshot":
    """Healthy baseline snapshot: everything 2 minutes old, service active."""
    base = {
        "now": NOW,
        "telemetry_last": NOW - timedelta(minutes=2),
        "broker_truth_last": NOW - timedelta(minutes=2),
        "market_data_last": NOW - timedelta(minutes=2),
        "service_active": True,
    }
    base.update(overrides)
    return watchdog.HealthSnapshot(**base)


def _command_aware_run(journal=None, service=None, captured=None):
    """Fake ``_run`` dispatching on argv[0] so main() can be driven end-to-end."""

    def _run(argv, *, timeout=15.0, stdin_text=None):
        program = str(argv[0]).rsplit("/", 1)[-1]
        if captured is not None and stdin_text is not None:
            captured.append(stdin_text)
        if program == "journalctl":
            return journal
        if program == "systemctl":
            return service or watchdog.CommandResult(0, "active\n", "", None)
        if program == "systemd-cat":
            return watchdog.CommandResult(0, "", "", None)
        return watchdog.CommandResult(0, "", "", None)

    return _run


def _parse_unit(path: Path) -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    parser.optionxform = str  # systemd keys are case-sensitive
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def _unit_keys(path: Path, section: str) -> dict[str, str]:
    parser = _parse_unit(path)
    assert parser.has_section(section), f"{path.name} is missing [{section}]"
    return dict(parser.items(section))


def _all_unit_directive_text() -> str:
    """Every *active* directive across all units (comments excluded).

    Comments legitimately discuss the forbidden directives ("NEVER use
    `Restart=always`"), so only executable lines may be asserted against.
    """
    lines: list[str] = []
    for path in sorted(DEPLOY.glob("*.service")) + sorted(DEPLOY.glob("*.timer")):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", ";")):
                continue
            lines.append(stripped)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 1. required: missing telemetry is critical (31 min => exit 2)
# ---------------------------------------------------------------------------


def test_missing_telemetry_critical():
    """A silent bot (no [telemetry] for 31 min) is critical and exits 2 (I1)."""
    verdict = watchdog.evaluate_health(_snap(telemetry_last=NOW - timedelta(minutes=31)))

    assert verdict.healthy is False
    assert verdict.severity == "critical"
    assert verdict.exit_code == 2
    assert "missing_telemetry" in verdict.reasons

    # Exactly at the boundary is still allowed (30 min is the contract), one
    # second past it is not.
    assert watchdog.evaluate_health(_snap(telemetry_last=NOW - timedelta(minutes=30))).exit_code == 0
    assert (
        watchdog.evaluate_health(_snap(telemetry_last=NOW - timedelta(seconds=1801))).exit_code == 2
    )

    # "No heartbeat ever observed" is the same failure, not a reason to stay quiet.
    never = watchdog.evaluate_health(_snap(telemetry_last=None))
    assert never.severity == "critical"
    assert never.exit_code == 2
    assert "missing_telemetry" in never.reasons


# ---------------------------------------------------------------------------
# 2. required: fresh telemetry is ok (2 min => exit 0)
# ---------------------------------------------------------------------------


def test_fresh_telemetry_ok():
    """A healthy bot produces ok/0 and therefore no alert (I2, no alert fatigue)."""
    verdict = watchdog.evaluate_health(_snap())

    assert verdict.healthy is True
    assert verdict.severity == "ok"
    assert verdict.exit_code == 0
    assert "missing_telemetry" not in verdict.reasons
    assert verdict.reasons == ("healthy",)


# ---------------------------------------------------------------------------
# 3. required: outside the active window is ok
# ---------------------------------------------------------------------------


def test_outside_active_window_is_ok():
    """Windowed equity mode: a parked bot outside its window is fine.

    ``NOW`` is 12:00 UTC; the window is the regular US session.
    """
    window = (time(13, 30), time(20, 0))
    outside = watchdog.evaluate_health(
        _snap(telemetry_last=NOW - timedelta(hours=8), service_active=False),
        active_window=window,
    )
    assert outside.healthy is True
    assert outside.reasons == ("outside_window",)
    assert outside.severity == "ok"
    assert outside.exit_code == 0

    # Same silent snapshot inside the window is critical: the window only
    # suppresses evaluation when the bot is not supposed to be running.
    inside = watchdog.evaluate_health(
        _snap(now=datetime(2026, 10, 25, 15, 0, tzinfo=timezone.utc), telemetry_last=NOW - timedelta(hours=8)),
        active_window=window,
    )
    assert inside.severity == "critical"
    assert inside.exit_code == 2

    # A window that wraps midnight (UTC session spanning the date line) must be
    # evaluated, not silently treated as "outside".
    wrapping = (time(22, 0), time(4, 0))
    late = watchdog.evaluate_health(
        _snap(now=datetime(2026, 10, 26, 2, 0, tzinfo=timezone.utc), telemetry_last=NOW - timedelta(hours=9)),
        active_window=wrapping,
    )
    assert late.severity == "critical"
    assert "outside_window" not in late.reasons

    # start == end means 24/7 (documented degenerate form).
    always = watchdog.evaluate_health(
        _snap(telemetry_last=NOW - timedelta(minutes=31)),
        active_window=(time(0, 0), time(0, 0)),
    )
    assert always.severity == "critical"

    assert watchdog.parse_active_window("13:30-20:00") == (time(13, 30), time(20, 0))
    with pytest.raises(ValueError):
        watchdog.parse_active_window("nonsense")


# ---------------------------------------------------------------------------
# 4. required: stale broker truth is critical (16 min)
# ---------------------------------------------------------------------------


def test_stale_broker_truth_critical():
    """16 min without broker reconciliation is critical (blind account state)."""
    verdict = watchdog.evaluate_health(_snap(broker_truth_last=NOW - timedelta(minutes=16)))

    assert verdict.healthy is False
    assert verdict.severity == "critical"
    assert verdict.exit_code == 2
    assert "stale_broker_truth" in verdict.reasons

    # 14 min is inside the 15-min budget.
    assert watchdog.evaluate_health(_snap(broker_truth_last=NOW - timedelta(minutes=14))).exit_code == 0

    # Unknown broker truth while holding inventory fails closed: an unreconciled
    # book is as dangerous as a stale one (SPEC-W1-13 negative case).
    unknown_while_holding = watchdog.evaluate_health(_snap(broker_truth_last=None, positions_open=True))
    assert unknown_while_holding.severity == "critical"
    assert "stale_broker_truth" in unknown_while_holding.reasons

    # ... but a flat book with no broker-truth artifact is not a failure, so a
    # fresh install does not page anyone before it has ever traded.
    flat = watchdog.evaluate_health(_snap(broker_truth_last=None, positions_open=False))
    assert flat.severity == "ok"

    # The keyword override is honoured (operator "what if we were holding?").
    forced = watchdog.evaluate_health(_snap(broker_truth_last=None), positions_open=True)
    assert forced.severity == "critical"


# ---------------------------------------------------------------------------
# 5. required: stale market data warn vs critical with positions
# ---------------------------------------------------------------------------


def test_stale_market_data_warn_vs_critical_with_positions():
    """16 min stale data => warn; 61 min while holding => critical."""
    warn = watchdog.evaluate_health(_snap(market_data_last=NOW - timedelta(minutes=16)))
    assert warn.healthy is False
    assert warn.severity == "warn"
    assert warn.exit_code == 1
    assert "stale_market_data" in warn.reasons
    assert "stale_market_data_with_positions" not in warn.reasons

    critical = watchdog.evaluate_health(
        _snap(market_data_last=NOW - timedelta(minutes=61), positions_open=True)
    )
    assert critical.severity == "critical"
    assert critical.exit_code == 2
    assert "stale_market_data_with_positions" in critical.reasons

    # Holding positions with data only 16 min old is still just a warn: the
    # 60-min escalator is what turns stale prices into "stops are blind".
    still_warn = watchdog.evaluate_health(
        _snap(market_data_last=NOW - timedelta(minutes=16), positions_open=True)
    )
    assert still_warn.severity == "warn"
    assert still_warn.exit_code == 1

    # Same 61-min gap while flat stays a warn (no exposure to protect).
    flat = watchdog.evaluate_health(_snap(market_data_last=NOW - timedelta(minutes=61)))
    assert flat.severity == "warn"

    # Keyword override beats the snapshot flag in both directions.
    forced = watchdog.evaluate_health(
        _snap(market_data_last=NOW - timedelta(minutes=61), positions_open=False),
        positions_open=True,
    )
    assert forced.severity == "critical"


# ---------------------------------------------------------------------------
# 6. required: service inactive in-window is critical
# ---------------------------------------------------------------------------


def test_service_inactive_critical():
    """The unit is not running while we are inside the trading window."""
    verdict = watchdog.evaluate_health(_snap(service_active=False))

    assert verdict.healthy is False
    assert verdict.severity == "critical"
    assert verdict.exit_code == 2
    assert "service_inactive" in verdict.reasons

    # Inactive *outside* the window is the 2026-10-14 crash parked by the
    # operator, not an outage.
    parked = watchdog.evaluate_health(
        _snap(service_active=False),
        active_window=(time(13, 30), time(20, 0)),
    )
    assert parked.severity == "ok"
    assert parked.reasons == ("outside_window",)


def test_unknown_service_state_is_critical():
    """Unavailable/blank ``systemctl`` is UNKNOWN, never healthy (reviewer gap 1).

    The old live path converted ``active is None`` into ``service_active=True``,
    so a monitor on a host without a readable systemd bus could report green over
    a stopped unit. Unknown service state now fails closed.
    """
    verdict = watchdog.evaluate_health(_snap(service_active=None))
    assert verdict.healthy is False
    assert verdict.severity == "critical"
    assert verdict.exit_code == 2
    assert "cannot_determine_service_state" in verdict.reasons
    # Unknown is not the same claim as "inactive": do not invent a shutdown.
    assert "service_inactive" not in verdict.reasons

    # The explicit flag covers callers that keep a historical ``True`` value.
    unknown_flag = watchdog.evaluate_health(_snap(service_state_known=False))
    assert unknown_flag.severity == "critical"
    assert unknown_flag.exit_code == 2
    assert "cannot_determine_service_state" in unknown_flag.reasons

    # A readable inactive unit keeps its own, distinct reason.
    inactive = watchdog.evaluate_health(_snap(service_active=False))
    assert "service_inactive" in inactive.reasons
    assert "cannot_determine_service_state" not in inactive.reasons


def test_collect_snapshot_keeps_unknown_service_state_unknown(tmp_path, monkeypatch, capsys):
    """Live collection must not fabricate `active` when systemctl fails (gap 1)."""
    models = tmp_path / "models"
    models.mkdir()
    market_data = tmp_path / "records.jsonl"
    market_data.write_text("{}\n", encoding="utf-8")
    stamp = (NOW - timedelta(minutes=2)).timestamp()
    os.utime(market_data, (stamp, stamp))
    telemetry = NOW - timedelta(minutes=2)

    def _run(argv, *, timeout=15.0, stdin_text=None):
        program = str(argv[0]).rsplit("/", 1)[-1]
        if program == "journalctl":
            line = json.dumps(
                {
                    "MESSAGE": "[telemetry] elapsed=1.0s",
                    "__REALTIME_TIMESTAMP": str(int(telemetry.timestamp() * 1e6)),
                }
            )
            return watchdog.CommandResult(0, line, "", None)
        return watchdog.CommandResult(None, error="systemctl timed out after 15.0s")

    monkeypatch.setattr(watchdog, "_run", _run)
    snapshot, diagnostics = watchdog.collect_snapshot(
        now=NOW,
        models_dir=models,
        market_data_paths=[market_data],
    )

    assert snapshot.service_active is None
    assert diagnostics["service_state"] == "unknown"
    verdict = watchdog.evaluate_health(snapshot)
    assert verdict.severity == "critical"
    assert verdict.exit_code == 2
    assert verdict.reasons == ("cannot_determine_service_state",)

    # End-to-end: fresh telemetry and fresh data are not enough to mask blindness.
    fresh = datetime.now(timezone.utc) - timedelta(minutes=2)

    def _run_live(argv, *, timeout=15.0, stdin_text=None):
        program = str(argv[0]).rsplit("/", 1)[-1]
        if program == "journalctl":
            line = json.dumps(
                {"MESSAGE": "[telemetry]", "__REALTIME_TIMESTAMP": str(int(fresh.timestamp() * 1e6))}
            )
            return watchdog.CommandResult(0, line, "", None)
        return watchdog.CommandResult(None, error="systemctl not found")

    monkeypatch.setattr(watchdog, "_run", _run_live)
    market_data.touch()
    code = watchdog.main(
        ["--once", "--models-dir", str(models), "--market-data-path", str(market_data), "--no-alert"]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 2
    assert payload["severity"] == "critical"
    assert payload["reasons"] == ["cannot_determine_service_state"]


def test_missing_market_data_warns_when_flat_and_critical_with_positions():
    """A missing market-data heartbeat is never silently fine (reviewer gap 2)."""
    flat = watchdog.evaluate_health(_snap(market_data_last=None))
    assert flat.healthy is False
    assert flat.severity == "warn"
    assert flat.exit_code == 1
    assert "missing_market_data" in flat.reasons
    assert "stale_market_data" not in flat.reasons

    holding = watchdog.evaluate_health(_snap(market_data_last=None, positions_open=True))
    assert holding.severity == "critical"
    assert holding.exit_code == 2
    assert "missing_market_data" in holding.reasons

    # Unknown exposure is treated like deployed capital: the bot may not be
    # able to price an exit, so a missing dataset is critical.
    unknown = watchdog.evaluate_health(_snap(market_data_last=None, positions_open=None))
    assert unknown.severity == "critical"
    assert unknown.exit_code == 2
    assert "missing_market_data" in unknown.reasons
    assert "unknown_position_exposure" in unknown.reasons

    # The flat-case warn never downgrades an existing critical reason.
    both = watchdog.evaluate_health(
        _snap(market_data_last=None, telemetry_last=NOW - timedelta(minutes=31))
    )
    assert both.severity == "critical"
    assert {"missing_market_data", "missing_telemetry"} <= set(both.reasons)


def test_unreadable_position_state_reports_unknown_exposure_and_escalates(tmp_path, monkeypatch):
    """Corrupt position state is UNKNOWN exposure, never a silent flat book (gap 3)."""
    models = tmp_path / "models"
    models.mkdir(parents=True)
    portfolio = models / "portfolio_state.json"
    portfolio.write_text('{"fifo": {"AAPL": [[1.0, 100.0]]}', encoding="utf-8")  # truncated

    reading = watchdog.read_state_files(models_dir=models)
    assert reading.positions_open is None
    assert reading.positions_source.startswith("unknown")
    assert "portfolio_state.json" in reading.positions_source

    # With every other channel fresh, unknown exposure is at least a warn.
    warn = watchdog.evaluate_health(_snap(positions_open=None))
    assert warn.healthy is False
    assert warn.severity == "warn"
    assert warn.exit_code == 1
    assert "unknown_position_exposure" in warn.reasons

    # Stale prices cannot be dismissed while exposure is unknown.
    stale_data = watchdog.evaluate_health(
        _snap(market_data_last=NOW - timedelta(minutes=16), positions_open=None)
    )
    assert stale_data.severity == "critical"
    assert "stale_market_data_with_positions" in stale_data.reasons

    # Neither can missing broker truth: we cannot prove the book either way.
    no_truth = watchdog.evaluate_health(_snap(broker_truth_last=None, positions_open=None))
    assert no_truth.severity == "critical"
    assert "stale_broker_truth" in no_truth.reasons

    # End-to-end through live collection: the corrupt artifact reaches the verdict.
    stamp = (NOW - timedelta(minutes=2)).timestamp()
    os.utime(portfolio, (stamp, stamp))  # isolate exposure from broker staleness
    market_data = tmp_path / "records.jsonl"
    market_data.write_text("{}\n", encoding="utf-8")
    os.utime(market_data, (stamp, stamp))
    telemetry = NOW - timedelta(minutes=2)

    def _run(argv, *, timeout=15.0, stdin_text=None):
        program = str(argv[0]).rsplit("/", 1)[-1]
        if program == "journalctl":
            line = json.dumps(
                {
                    "MESSAGE": "[telemetry] elapsed=1.0s",
                    "__REALTIME_TIMESTAMP": str(int(telemetry.timestamp() * 1e6)),
                }
            )
            return watchdog.CommandResult(0, line, "", None)
        return watchdog.CommandResult(0, "active\n", "", None)

    monkeypatch.setattr(watchdog, "_run", _run)
    snapshot, _ = watchdog.collect_snapshot(
        now=NOW, models_dir=models, market_data_paths=[market_data]
    )
    assert snapshot.positions_open is None
    verdict = watchdog.evaluate_health(snapshot)
    assert verdict.severity == "warn"
    assert "unknown_position_exposure" in verdict.reasons

    # ...and a missing market-data artifact makes the same snapshot critical.
    snapshot_no_data, _ = watchdog.collect_snapshot(
        now=NOW, models_dir=models, market_data_paths=[tmp_path / "absent.jsonl"]
    )
    assert snapshot_no_data.positions_open is None
    verdict_no_data = watchdog.evaluate_health(snapshot_no_data)
    assert verdict_no_data.severity == "critical"
    assert verdict_no_data.exit_code == 2
    assert "missing_market_data" in verdict_no_data.reasons


# ---------------------------------------------------------------------------
# 7. required: future timestamp is a warn, never a crash
# ---------------------------------------------------------------------------


def test_future_timestamp_warn():
    """Clock skew (timestamp > now) is warn/future_timestamp, never an exception (I3)."""
    verdict = watchdog.evaluate_health(_snap(telemetry_last=NOW + timedelta(hours=1)))

    assert verdict.severity == "warn"
    assert verdict.exit_code == 1
    assert "future_timestamp" in verdict.reasons
    # A future stamp must not create a false "stale" alarm on top of the warn.
    assert "missing_telemetry" not in verdict.reasons
    assert "stale_broker_truth" not in verdict.reasons

    for field in ("broker_truth_last", "market_data_last"):
        skewed = watchdog.evaluate_health(_snap(**{field: NOW + timedelta(hours=1)}))
        assert skewed.severity == "warn"
        assert "future_timestamp" in skewed.reasons

    # Naive vs aware mix must not raise either.
    naive_now = datetime(2026, 10, 25, 12, 0)
    mixed = watchdog.evaluate_health(
        watchdog.HealthSnapshot(
            now=naive_now,
            telemetry_last=datetime(2026, 10, 25, 13, 0),  # naive, 1h in the future
            broker_truth_last=datetime(2026, 10, 25, 11, 59, tzinfo=timezone.utc),
            market_data_last=datetime(2026, 10, 25, 11, 59, tzinfo=timezone.utc),
            service_active=True,
        )
    )
    assert mixed.severity == "warn"
    assert "future_timestamp" in mixed.reasons


# ---------------------------------------------------------------------------
# extra: journal unreadable is critical even when everything else looks fine
# ---------------------------------------------------------------------------


def test_journal_unreadable_never_ok():
    verdict = watchdog.evaluate_health(_snap(journal_readable=False))
    assert verdict.healthy is False
    assert verdict.severity == "critical"
    assert verdict.exit_code == 2
    assert verdict.reasons == ("cannot_read_journal",)


def test_ops_docs_keep_the_goal_and_fail_closed_contracts():
    """SPEC-W1-12: docs quote the real goal, stay honest, and hide runtime data.

    Assertions are on required contracts (verbatim goal sentence, reason codes,
    ignore patterns) rather than layout or styling, so wording can still be
    improved without breaking the test.
    """
    vision_lines = (PROJECT_ROOT / "Vision.md").read_text(encoding="utf-8").splitlines()
    goal = next(line.strip() for line in vision_lines if line.startswith("Final goal:"))
    assert goal.startswith("Final goal: production-ready, risk-adjusted net-profitable")

    def _flat(text: str) -> str:
        return " ".join(text.replace(">", " ").split())

    ops = (PROJECT_ROOT / "OPERATIONS.md").read_text(encoding="utf-8")
    assert goal in _flat(ops), "OPERATIONS.md must quote the Vision final goal verbatim"

    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    for contract in (
        "cannot_determine_service_state",
        "missing_market_data",
        "unknown_position_exposure",
        "models/breaker_state.json",
        "reference_price",
    ):
        assert contract in ops, f"OPERATIONS.md must document {contract}"
        assert contract in readme, f"README.md must document {contract}"

    simple = (PROJECT_ROOT / "README_SIMPLE.md").read_text(encoding="utf-8")
    assert "can only ever lose pennies" not in simple
    assert "per-order cap" in simple  # bounded by the profile, not "pennies"
    assert "How changes are tested before the robot is trusted" in simple
    assert "profitability is unproven" in simple.lower()
    for requirement in ("leak-free walk-forward", "next-bar causal replay", "paper evidence"):
        assert requirement in simple.lower(), f"README_SIMPLE.md must state {requirement}"

    ignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (
        "models/**/*.json",
        "models/**/*.jsonl",
        "models/**/*.db*",
        "models/**/*.bak*",
        "models/**/*.tmp*",
        "models/**/.registry.lock",
        "data/feature_store/",
        "daily_sentiment.json",
        "historical_sentiment.csv",
        "order_acks_log.csv",
        "orders_log.csv",
        "fills_log.csv",
        "trades_log.csv",
    ):
        assert pattern in ignore, f".gitignore must block {pattern}"


# ---------------------------------------------------------------------------
# 8. required: unit files carry the required directives
# ---------------------------------------------------------------------------


def test_unit_files_contain_required_directives():
    bot = DEPLOY / "financebot.service"
    watchdog_unit = DEPLOY / "financebot-watchdog.service"
    timer = DEPLOY / "financebot-watchdog.timer"
    alert = DEPLOY / "financebot-alert@.service"
    for path in (bot, watchdog_unit, timer, alert):
        assert path.is_file(), f"missing {path}"

    # --- the bot unit: OnFailure hook, restart policy, no Restart=always ------
    bot_unit = _unit_keys(bot, "Unit")
    assert bot_unit.get("OnFailure") == "financebot-alert@%n.service"
    bot_service = _unit_keys(bot, "Service")
    assert bot_service.get("Restart") == "on-failure"
    # Misleading "restarts are harmless" comment must be gone; the replacement
    # names the SPEC-W1-14 quarantine dependency that makes restarts safe.
    bot_text = bot.read_text(encoding="utf-8")
    assert "SPEC-W1-13" in bot_text and "SPEC-W1-14" in bot_text
    assert "quarantin" in bot_text.lower()

    # --- the watchdog unit: oneshot CLI + its own failure hook -----------------
    watchdog_unit_section = _unit_keys(watchdog_unit, "Unit")
    assert watchdog_unit_section.get("OnFailure") == "financebot-alert@%n.service"
    watchdog_service = _unit_keys(watchdog_unit, "Service")
    assert watchdog_service.get("Type") == "oneshot"
    exec_start = watchdog_service.get("ExecStart", "")
    assert exec_start.startswith("/opt/financebot/.venv/bin/python ")
    assert "/opt/financebot/ops/watchdog.py" in exec_start
    assert exec_start.rstrip().endswith("--once")
    # Independent of the bot's memory cap (invariant I4).
    assert watchdog_service.get("MemoryMax")

    # --- the timer: every 5 minutes and persistent ----------------------------
    timer_section = _unit_keys(timer, "Timer")
    schedule = (timer_section.get("OnCalendar") or "").replace(" ", "")
    on_active = timer_section.get("OnUnitActiveSec")
    every_five_minutes = schedule in {"*:0/5", "*-*-* *:0/5"} or on_active == "5min"
    assert every_five_minutes, f"unexpected schedule: {schedule!r} / {on_active!r}"
    assert timer_section.get("Persistent", "").lower() == "true"
    assert _unit_keys(timer, "Install").get("WantedBy") == "timers.target"

    # --- the alert template: journal line + bounded optional webhook ----------
    # A Type=oneshot unit may carry several ExecStart= lines, so scan the raw
    # directive lines instead of a parser that would keep only the last one.
    _unit_keys(alert, "Service")  # asserts the [Service] section exists
    alert_exec_lines = [
        line.strip()
        for line in alert.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("ExecStart")
    ]
    journal_leg = [line for line in alert_exec_lines if "systemd-cat" in line]
    webhook_leg = [line for line in alert_exec_lines if "FINANCEBOT_ALERT_WEBHOOK" in line]
    assert len(alert_exec_lines) == 2
    assert journal_leg and "[ALERT]" in journal_leg[0] and "%i" in journal_leg[0]
    # A single `%` opens a systemd *specifier*: `%s` expands to the user's shell,
    # so an unescaped `printf "%s\n"` silently journals `/bin/bash` instead of the
    # alert payload (observed live via `systemctl show -p ExecStart`). Any literal
    # percent handed to the shell must therefore be doubled. The shell-level test
    # above cannot catch this because it feeds the snippet straight to /bin/sh,
    # bypassing specifier expansion -- hence this source-level assertion. Systemd
    # only expands specifiers in directive *values* (`#` comment lines are inert),
    # so the check is scoped to the active directives.
    alert_directives = "\n".join(
        line for line in alert.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")
    )
    assert "%%s" in alert_directives, (
        "deploy/financebot-alert@.service must escape its printf format as %%s"
    )
    assert "%s" not in alert_directives.replace("%%s", ""), (
        "unescaped `%s` in a unit directive is expanded by systemd to the user shell "
        "(`/bin/bash`), so the journal entry loses the [ALERT] payload"
    )
    # The webhook is optional and bounded; a leading `-` keeps any failure
    # (unset URL, DNS, timeout, 5xx) from failing the alert unit.
    assert webhook_leg and "--max-time 5" in webhook_leg[0]
    assert webhook_leg[0].startswith("ExecStart=-")

    # --- global invariants ---------------------------------------------------
    all_text = _all_unit_directive_text()
    assert "Restart=always" not in all_text
    # Only the bot is long-running, and it is on-failure.
    for path in sorted(DEPLOY.glob("*.service")):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("restart="):
                assert stripped.lower() == "restart=on-failure", f"{path.name}: {stripped}"


# ---------------------------------------------------------------------------
# 9. required: journald drop-in keeps storage persistent and capped
# ---------------------------------------------------------------------------


def _systemd_expand(value: str, instance: str) -> str:
    """Apply the systemd rules our units rely on (systemd.service(5)).

    ``%%`` -> literal ``%``, ``%i`` -> instance name, ``$$`` -> literal ``$``
    ("to pass a literal dollar sign, use `$$`"), ``$(`` and everything else are
    left untouched because systemd does not treat them as expansions.
    """
    value = value.replace("$$", "\x00")
    value = value.replace("%%", "%").replace("%i", instance)
    return value.replace("\x00", "$")


def _unit_exec_start(unit_path: Path, instance: str = "financebot.service") -> list[tuple[bool, str]]:
    entries: list[tuple[bool, str]] = []
    for raw in unit_path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped.startswith("ExecStart="):
            continue
        value = stripped.split("=", 1)[1]
        ignore_failure = value.startswith("-")
        if ignore_failure:
            value = value[1:]
        entries.append((ignore_failure, _systemd_expand(value, instance)))
    return entries


def test_alert_unit_execstart_journals_and_tolerates_webhook_timeout(tmp_path):
    """The alert unit really does journal an [ALERT] line and survives a curl timeout.

    The shell snippets are executed exactly as systemd would (``/bin/sh -c``,
    specifiers expanded, ``$$`` collapsed) against stub ``systemd-cat``/``curl``
    binaries -- so no live journald, no network, and a webhook that times out
    (curl exit 28) cannot fail the unit (SPEC-W1-13 negative case).
    """
    sh = shutil.which("sh") or "/bin/sh"
    if not Path(sh).exists():  # pragma: no cover - Linux hosts only
        pytest.skip("no POSIX shell available")

    journal_log = tmp_path / "journal.log"
    curl_log = tmp_path / "curl.log"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "systemd-cat").write_text(f'#!/bin/sh\ncat >> {journal_log}\n', encoding="utf-8")
    (stubs / "curl").write_text(f'#!/bin/sh\necho "$*" >> {curl_log}\nexit 28\n', encoding="utf-8")
    for stub in stubs.iterdir():
        stub.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{stubs}:{env.get('PATH', '')}"
    env.pop("FINANCEBOT_ALERT_WEBHOOK", None)

    snippets = _unit_exec_start(DEPLOY / "financebot-alert@.service")
    assert len(snippets) == 2, "expected one journal leg and one webhook leg"

    for ignore_failure, command in snippets:
        completed = subprocess.run(
            [sh, "-c", command], capture_output=True, text=True, timeout=60, env=env, check=False
        )
        assert completed.returncode == 0, completed.stderr
        assert not completed.stderr.strip(), completed.stderr

    alert_line = journal_log.read_text(encoding="utf-8").strip()
    assert alert_line.startswith("[ALERT] ")
    assert "unit=financebot.service" in alert_line
    assert "severity=critical" in alert_line
    # Unset webhook => the curl leg exits before posting anything.
    assert not curl_log.exists()

    # Now with a webhook configured: shell-quoted URL is passed through, curl
    # times out (exit 28), and the ignore-failure ExecStart still exits 0.
    webhook_leg = next(command for _, command in snippets if "FINANCEBOT_ALERT_WEBHOOK" in command)
    completed = subprocess.run(
        [sh, "-c", webhook_leg],
        capture_output=True,
        text=True,
        timeout=60,
        env=dict(env, FINANCEBOT_ALERT_WEBHOOK="https://hooks.example.invalid/T0/SECRET"),
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    curl_args = curl_log.read_text(encoding="utf-8").strip()
    assert "--max-time 5" in curl_args
    assert curl_args.rstrip().endswith("https://hooks.example.invalid/T0/SECRET")


def test_journald_dropin_has_persistent_storage_and_cap():
    dropin = DEPLOY / "journald-financebot.conf"
    assert dropin.is_file()

    parser = configparser.RawConfigParser(strict=False)
    parser.optionxform = str
    parser.read_string(dropin.read_text(encoding="utf-8"))
    assert parser.has_section("Journal")
    journal = dict(parser.items("Journal"))

    assert journal["Storage"] == "persistent"
    assert journal["SystemMaxUse"] == "2G"
    assert journal["SystemMaxFileSize"] == "200M"
    assert journal["MaxRetentionSec"] == "30day"
    assert journal["Compress"].lower() == "yes"


# ---------------------------------------------------------------------------
# Negative / adversarial
# ---------------------------------------------------------------------------


def _journal_failure(text: str) -> "watchdog.CommandResult":
    return watchdog.CommandResult(1, "", text, None)


def _write_flat_state(tmp_path: Path) -> Path:
    models = tmp_path / "models"
    models.mkdir(parents=True, exist_ok=True)
    return models


def test_journalctl_permission_denied_is_critical(tmp_path, monkeypatch, capsys):
    """Permission denied => critical/cannot_read_journal, never ok."""
    models = _write_flat_state(tmp_path)
    monkeypatch.setattr(
        watchdog,
        "_run",
        _command_aware_run(
            journal=_journal_failure("Failed to open /var/log/journal: Permission denied")
        ),
    )

    code = watchdog.main(["--once", "--models-dir", str(models), "--no-alert"])

    assert code == 2
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["severity"] == "critical"
    assert payload["reasons"] == ["cannot_read_journal"]
    assert payload["snapshot"]["journal_readable"] is False

    # And the pure verdict agrees.
    assert watchdog.evaluate_health(_snap(journal_readable=False)).exit_code == 2


def test_journalctl_missing_binary_is_critical(tmp_path, monkeypatch, capsys):
    """journalctl absent (or timing out) => critical, never healthy."""
    models = _write_flat_state(tmp_path)
    monkeypatch.setattr(
        watchdog,
        "_run",
        _command_aware_run(journal=watchdog.CommandResult(None, error="journalctl not found")),
    )

    code = watchdog.main(["--once", "--models-dir", str(models), "--no-alert"])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 2
    assert payload["reasons"] == ["cannot_read_journal"]

    # A timeout is the same class of blindness.
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: watchdog.CommandResult(None, error="journalctl timed out after 15.0s"),
    )
    reading = watchdog.read_journal_telemetry(unit="financebot")
    assert reading.readable is False
    assert "timed out" in reading.detail


def test_journal_telemetry_parsing_picks_newest_marker(monkeypatch):
    """Only the newest [telemetry] line counts; noise and future-ish stamps are ignored."""
    newest = NOW - timedelta(minutes=3)
    older = NOW - timedelta(minutes=40)
    lines = [
        json.dumps({"MESSAGE": "[startup] booting", "__REALTIME_TIMESTAMP": str(int(older.timestamp() * 1e6))}),
        json.dumps({"MESSAGE": "[telemetry] elapsed=1.0s", "__REALTIME_TIMESTAMP": str(int(older.timestamp() * 1e6))}),
        json.dumps({"MESSAGE": "[telemetry] elapsed=2.0s", "__REALTIME_TIMESTAMP": str(int(newest.timestamp() * 1e6))}),
        "not-json noise from journalctl",
        json.dumps({"MESSAGE": "[loop] unrelated", "__REALTIME_TIMESTAMP": str(int(NOW.timestamp() * 1e6))}),
    ]
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: watchdog.CommandResult(0, "\n".join(lines), "", None),
    )
    reading = watchdog.read_journal_telemetry(unit="financebot")

    assert reading.readable is True
    assert reading.marker_hits == 2
    assert reading.last_telemetry is not None
    assert abs((reading.last_telemetry - newest).total_seconds()) < 1.0


def test_webhook_timeout_still_journals_and_keeps_exit_code(monkeypatch, capsys):
    """A hanging/broken webhook cannot hang the run or change the verdict."""
    journal_lines: list[str] = []

    def _recording_writer(line: str) -> bool:
        journal_lines.append(line)
        return True

    def _timed_out(url: str, payload: str, timeout: float):
        raise socket.timeout("webhook timed out")

    monkeypatch.setattr(watchdog, "_post_webhook", _timed_out)

    verdict = watchdog.evaluate_health(_snap(telemetry_last=NOW - timedelta(minutes=31)))
    assert verdict.exit_code == 2

    result = watchdog.send_alert(
        verdict,
        snapshot=_snap(telemetry_last=NOW - timedelta(minutes=31)),
        unit="financebot",
        webhook="https://alerts.invalid/hook",
        webhook_timeout=0.05,
        journal_writer=_recording_writer,
    )

    # Journal entry of record exists and is structured; the webhook failure is
    # recorded but terminal (no retry, no exception).
    assert result.journal_written is True
    assert journal_lines and journal_lines[0].startswith("[ALERT] ")
    assert "severity=critical" in journal_lines[0]
    assert "missing_telemetry" in journal_lines[0]
    assert result.webhook_attempted is True
    assert result.webhook_ok is False
    assert any("webhook_failed" in note for note in result.detail)

    # End-to-end: same failure injected into the CLI keeps exit code 2 and still
    # writes the journal line through systemd-cat.
    captured: list[str] = []
    monkeypatch.setattr(watchdog, "_run", _command_aware_run(captured=captured))
    code = watchdog.main(
        [
            "--once",
            "--simulate-silence",
            "31m",
            "--webhook",
            "https://alerts.invalid/hook",
            "--webhook-timeout",
            "0.05",
        ]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 2
    assert payload["exit_code"] == 2
    assert payload["alert"]["webhook_ok"] is False
    assert payload["alert"]["journal_written"] is True
    assert any("[ALERT]" in line for line in captured)


def test_webhook_unreachable_is_bounded_and_non_fatal():
    """The real poster fails fast against a closed loopback port (no infinite retry)."""
    verdict = watchdog.evaluate_health(_snap(telemetry_last=NOW - timedelta(minutes=31)))
    result = watchdog.send_alert(
        verdict,
        unit="financebot",
        webhook="http://127.0.0.1:1/never-listening",
        webhook_timeout=0.2,
        journal_writer=lambda line: True,
    )
    assert result.webhook_attempted is True
    assert result.webhook_ok is False
    assert result.journal_written is True


# ---------------------------------------------------------------------------
# CLI drill: --once --simulate-silence 31m => exit 2
# ---------------------------------------------------------------------------


def test_cli_simulate_silence_31m_exits_2(capsys):
    """Invariant I1, in-process: the documented drill returns exit code 2."""
    code = watchdog.main(["--once", "--simulate-silence", "31m", "--models-dir", "nonexistent", "--no-alert"])
    stdout = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(stdout[-1])

    assert code == 2
    assert payload["exit_code"] == 2
    assert payload["severity"] == "critical"
    assert payload["healthy"] is False
    assert "missing_telemetry" in payload["reasons"]
    assert payload["diagnostics"]["mode"] == "drill"


def test_cli_simulate_silence_31m_exits_2_as_subprocess():
    """The same drill through the real interpreter + argv path an operator uses."""
    completed = subprocess.run(
        [sys.executable, str(WATCHDOG_PATH), "--once", "--simulate-silence", "31m", "--no-alert"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 2, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["severity"] == "critical"
    assert "missing_telemetry" in payload["reasons"]


def test_simulate_silence_under_threshold_is_ok(capsys):
    """The drill is calibrated: 10 min of silence is healthy, so it never cries wolf."""
    code = watchdog.main(["--once", "--simulate-silence", "10m", "--models-dir", "nonexistent", "--no-alert"])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0
    assert payload["reasons"] == ["healthy"]


def test_cli_duration_forms_are_accepted(capsys):
    """31m / 1860s / 2h are all the operator-facing forms documented in the spec."""
    assert watchdog.parse_duration("31m") == timedelta(minutes=31)
    assert watchdog.parse_duration("1860s") == timedelta(seconds=1860)
    assert watchdog.parse_duration("2h") == timedelta(hours=2)
    assert watchdog.parse_duration("90") == timedelta(seconds=90)
    assert watchdog.parse_duration("1d") == timedelta(days=1)
    for bad in ("", "3x", "-5m", "0m"):
        with pytest.raises(ValueError):
            watchdog.parse_duration(bad)

    for value in ("1860s", "2h"):
        code = watchdog.main(["--once", "--simulate-silence", value, "--models-dir", "nonexistent", "--no-alert"])
        assert code == 2
        capsys.readouterr()


def test_simulate_silence_ignores_active_window(capsys):
    """A drill must never be silenced by the trading-window shortcut."""
    code = watchdog.main(
        [
            "--once",
            "--simulate-silence",
            "31m",
            "--active-window",
            "13:30-20:00",
            "--models-dir",
            "nonexistent",
            "--no-alert",
        ]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 2
    assert "outside_window" not in payload["reasons"]


def test_trigger_systemd_alert_only_on_critical(monkeypatch):
    """`systemctl start financebot-alert@watchdog.service` fires for critical only."""
    calls: list[list[str]] = []

    def _run(argv, *, timeout=15.0, stdin_text=None):
        calls.append([str(item) for item in argv])
        return watchdog.CommandResult(0, "", "", None)

    monkeypatch.setattr(watchdog, "_run", _run)

    assert watchdog.trigger_systemd_alert() is True
    assert calls[-1][:2] == ["systemctl", "start"]
    assert calls[-1][2] == "financebot-alert@watchdog.service"

    # A denied/unavailable trigger is reported, never fatal.
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: watchdog.CommandResult(1, "", "Access denied", None),
    )
    assert watchdog.trigger_systemd_alert() is False


def test_read_service_active_does_not_invent_a_shutdown(monkeypatch):
    """Unknown service state must not be reported as 'inactive' (false alarm)."""
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: watchdog.CommandResult(0, "active\n", "", None),
    )
    assert watchdog.read_service_active(unit="financebot") == (True, "active")

    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: watchdog.CommandResult(3, "inactive\n", "", None),
    )
    assert watchdog.read_service_active(unit="financebot") == (False, "inactive")

    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: watchdog.CommandResult(
            1, "", "System has not been booted with systemd as init system", None
        ),
    )
    active, detail = watchdog.read_service_active(unit="financebot")
    assert active is None
    assert "systemd" in detail


def test_detect_positions_open_shapes(tmp_path):
    """Both persisted lot shapes are understood; empty books stay flat."""
    models = tmp_path / "models"
    models.mkdir()

    flat = models / "inventory_state.json"
    flat.write_text(json.dumps({"AAPL": [], "PSQ": []}), encoding="utf-8")
    assert watchdog.detect_positions_open([flat])[0] is False

    holding = models / "portfolio_state.json"
    holding.write_text(
        json.dumps(
            {
                "processed_fill_ids": ["f1", "f2"],
                "realized_pnl": 12.5,
                "order_ref_price": {"AAPL": 190.0},
                "pending_buy_notional": {},
                "fifo": {"AAPL": [[1.5, 190.0]]},
            }
        ),
        encoding="utf-8",
    )
    assert watchdog.detect_positions_open([holding]) == (True, "portfolio_state.json:fifo")

    closed = models / "closed.json"
    closed.write_text(json.dumps({"fifo": {"AAPL": [], "PSQ": []}}), encoding="utf-8")
    assert watchdog.detect_positions_open([closed])[0] is False

    # Unreadable/corrupt state is UNKNOWN exposure (never "flat") and must not
    # raise: a silently-flat monitor would stop escalating missing data/truth.
    broken = models / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert watchdog.detect_positions_open([broken]) == (None, "unknown:broken.json")
    # Corruption wins over a readable flat sibling: the unreadable artifact may
    # be the authoritative book.
    assert watchdog.detect_positions_open([broken, flat]) == (None, "unknown:broken.json")
    # ...but a proven-open lot anywhere still wins: exposure is exposure.
    assert watchdog.detect_positions_open([broken, holding])[0] is True
    # An absent artifact is not corruption: a host that never traded is flat.
    assert watchdog.detect_positions_open([models / "never_written.json"]) == (False, "absent")


def test_collect_snapshot_live_wires_journal_and_state(tmp_path, monkeypatch):
    """Live mode reads the real seams: one silent channel is enough to page."""
    models = tmp_path / "models"
    models.mkdir()
    truth_path = models / "portfolio_state.json"
    truth_path.write_text(json.dumps({"fifo": {"AAPL": [[1.0, 100.0]]}}), encoding="utf-8")
    # Pin the artifact mtime to the synthetic clock so the test never depends on
    # the wall clock (or trips the clock-skew rule).
    truth_stamp = (NOW - timedelta(minutes=4)).timestamp()
    os.utime(truth_path, (truth_stamp, truth_stamp))

    telemetry = NOW - timedelta(minutes=31)
    seen: dict[str, list[str]] = {}

    def _run(argv, *, timeout=15.0, stdin_text=None):
        program = str(argv[0]).rsplit("/", 1)[-1]
        seen.setdefault(program, []).append(" ".join(str(item) for item in argv))
        if program == "journalctl":
            line = json.dumps(
                {"MESSAGE": "[telemetry] elapsed=1.0s", "__REALTIME_TIMESTAMP": str(int(telemetry.timestamp() * 1e6))}
            )
            return watchdog.CommandResult(0, line, "", None)
        return watchdog.CommandResult(0, "active\n", "", None)

    monkeypatch.setattr(watchdog, "_run", _run)
    snapshot, diagnostics = watchdog.collect_snapshot(
        now=NOW,
        models_dir=models,
        market_data_paths=[models / "missing_market_data.json"],
    )

    assert "journalctl" in seen and "systemctl" in seen
    assert snapshot.journal_readable is True
    assert snapshot.telemetry_last == telemetry
    assert snapshot.service_active is True
    assert snapshot.positions_open is True
    assert snapshot.market_data_last is None  # absent artifact => unknown, not stale
    assert abs((snapshot.broker_truth_last - (NOW - timedelta(minutes=4))).total_seconds()) < 1.0
    assert diagnostics["mode"] == "live"

    verdict = watchdog.evaluate_health(snapshot)
    assert verdict.severity == "critical"
    assert "missing_telemetry" in verdict.reasons
    # A missing market-data heartbeat while holding inventory is critical too.
    assert "missing_market_data" in verdict.reasons


def test_healthy_bot_emits_no_alert(tmp_path, monkeypatch, capsys):
    """Invariant I2: a healthy bot produces ok/0 and NO alert (no alert fatigue)."""
    fresh = datetime.now(timezone.utc) - timedelta(minutes=2)
    # A real healthy bot has a fresh market-data artifact; the watchdog now warns
    # when that heartbeat is missing, so the fixture must provide it.
    market_data = tmp_path / "records.jsonl"
    market_data.write_text("{}\n", encoding="utf-8")
    os.utime(market_data, (fresh.timestamp(), fresh.timestamp()))
    line = json.dumps(
        {"MESSAGE": "[telemetry] elapsed=1.0s", "__REALTIME_TIMESTAMP": str(int(fresh.timestamp() * 1e6))}
    )
    journal_lines: list[str] = []
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: (
            watchdog.CommandResult(0, line, "", None)
            if str(argv[0]).endswith("journalctl")
            else watchdog.CommandResult(0, "active\n", "", None)
        ),
    )
    monkeypatch.setattr(
        watchdog,
        "_journal_line",
        lambda text, **kwargs: journal_lines.append(text) or watchdog.JournalWrite(True, "injected"),
    )

    code = watchdog.main(
        ["--once", "--models-dir", "nonexistent", "--market-data-path", str(market_data)]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert code == 0
    assert payload["severity"] == "ok"
    assert payload["alert"] is None
    assert journal_lines == []


# ---------------------------------------------------------------------------
# SPEC-W1-13: the legacy engine's per-pass heartbeat (models/bot_state.json)
# ---------------------------------------------------------------------------


def test_legacy_bot_state_heartbeat_produces_healthy_tick(tmp_path, monkeypatch, capsys):
    """A healthy legacy host must report ok/0, not a permanent missing signal.

    The legacy engine (``src/execution.run``) writes no
    ``models/portfolio_state.json`` and no ``data/feature_store``: its only
    per-pass broker-truth / market-data artifacts are the ISO stamps
    ``_record_watchdog_heartbeat`` puts in ``models/bot_state.json``. Without
    that fallback the watchdog warned ``missing_market_data`` on every tick of a
    perfectly healthy legacy host.
    """
    models = tmp_path / "models"
    models.mkdir()
    fresh = datetime.now(timezone.utc) - timedelta(minutes=2)
    (models / "bot_state.json").write_text(
        json.dumps(
            {
                "anchor_equity": 10_000.0,
                "anchor_ts": fresh.isoformat(),
                "equity_samples": [{"ts": fresh.isoformat(), "equity": 10_000.0}],
                "last_broker_truth_at": fresh.isoformat(),
                "last_market_data_at": fresh.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    # No feature store on a legacy host: point the default discovery at a path
    # that genuinely does not exist so the bot_state fallback is what answers.
    monkeypatch.setattr(
        watchdog, "DEFAULT_MARKET_DATA_PATHS", (tmp_path / "no_feature_store",)
    )

    reading = watchdog.read_state_files(models_dir=models)
    assert reading.positions_source == "absent"  # flat, provably (no book written)
    assert reading.broker_truth_last is not None
    assert reading.market_data_last is not None
    assert abs((reading.broker_truth_last - fresh).total_seconds()) < 1.0
    assert abs((reading.market_data_last - fresh).total_seconds()) < 1.0
    assert any("bot_state.json:last_broker_truth_at" in item for item in reading.detail)
    assert any("bot_state.json:last_market_data_at" in item for item in reading.detail)

    line = json.dumps(
        {
            "MESSAGE": "[telemetry] elapsed=1.0s",
            "__REALTIME_TIMESTAMP": str(int(fresh.timestamp() * 1e6)),
        }
    )
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: (
            watchdog.CommandResult(0, line, "", None)
            if str(argv[0]).endswith("journalctl")
            else watchdog.CommandResult(0, "active\n", "", None)
        ),
    )

    code = watchdog.main(["--once", "--models-dir", str(models), "--no-alert"])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert code == 0
    assert payload["severity"] == "ok"
    assert payload["healthy"] is True
    assert payload["reasons"] == ["healthy"]
    assert payload["snapshot"]["broker_truth_last"] is not None
    assert payload["snapshot"]["market_data_last"] is not None


def test_journal_telemetry_equity_and_loop_price_lines_supply_live_legacy_timestamps(tmp_path, monkeypatch, capsys):
    """The live legacy host's journal lines are per-pass broker/market truth.

    The pre-Wave-1 ``/opt/financebot`` build journals, every 150 s pass::

        [telemetry] pass start: equity=24500.00 positions=2
        [loop] AAPL: P(up)=0.510 price=344.35 action=hold

    but only rewrites ``models/bot_state.json`` once per 24 h (breaker anchor),
    and writes no feature store at all. Before this rule the watchdog read that
    24-h-old state file and paged ``stale_broker_truth`` on a perfectly healthy,
    fully progressing loop. The journal candidates must win by ``max`` -- never
    by lowering a threshold -- so the same host reports ``ok``/``0``.
    """
    models = tmp_path / "models"
    models.mkdir()
    now = datetime.now(timezone.utc)
    stale = now - timedelta(hours=20)
    # Pre-Wave-1 bot_state.json: only the 24h breaker anchor, no heartbeat keys.
    state_path = models / "bot_state.json"
    state_path.write_text(
        json.dumps({"anchor_ts": stale.isoformat(), "anchor_equity": 24_500.0}),
        encoding="utf-8",
    )
    os.utime(state_path, (stale.timestamp(), stale.timestamp()))
    # The host holds inventory, so the strict holding thresholds apply.
    (models / "inventory_state.json").write_text(
        json.dumps({"AAPL": [[1.5, 190.0]]}), encoding="utf-8"
    )
    # No feature store on the legacy host: the default discovery must miss.
    monkeypatch.setattr(watchdog, "DEFAULT_MARKET_DATA_PATHS", (tmp_path / "no_feature_store",))

    telemetry_stamp = now - timedelta(minutes=2, seconds=30)
    loop_stamp = now - timedelta(minutes=2)
    lines = [
        json.dumps(
            {
                "MESSAGE": "[telemetry] pass start: equity=24500.00 positions=2",
                "__REALTIME_TIMESTAMP": str(int(telemetry_stamp.timestamp() * 1e6)),
            }
        ),
        json.dumps(
            {
                "MESSAGE": "[loop] AAPL: P(up)=0.510 price=344.35 action=hold",
                "__REALTIME_TIMESTAMP": str(int(loop_stamp.timestamp() * 1e6)),
            }
        ),
    ]
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: (
            watchdog.CommandResult(0, "\n".join(lines), "", None)
            if str(argv[0]).endswith("journalctl")
            else watchdog.CommandResult(0, "active\n", "", None)
        ),
    )

    # The scrape itself: one candidate per channel, newest per channel wins.
    reading = watchdog.read_journal_telemetry(unit="financebot")
    assert reading.readable is True
    assert reading.marker_hits == 1
    assert reading.broker_truth_hits == 1
    assert reading.market_data_hits == 1
    assert abs((reading.broker_truth_last - telemetry_stamp).total_seconds()) < 1.0
    assert abs((reading.market_data_last - loop_stamp).total_seconds()) < 1.0

    # The state file still ages truthfully -- nothing was rewritten to fake it.
    assert abs((watchdog.read_state_files(models_dir=models).broker_truth_last - stale).total_seconds()) < 1.0

    code = watchdog.main(["--once", "--models-dir", str(models), "--no-alert"])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert code == 0
    assert payload["healthy"] is True
    assert payload["severity"] == "ok"
    assert payload["exit_code"] == 0
    assert payload["reasons"] == ["healthy"]
    assert abs(
        (datetime.fromisoformat(payload["snapshot"]["broker_truth_last"]) - telemetry_stamp).total_seconds()
    ) < 1.0
    assert abs(
        (datetime.fromisoformat(payload["snapshot"]["market_data_last"]) - loop_stamp).total_seconds()
    ) < 1.0
    # Provenance is auditable: journal supplied the fresh stamps, state did not.
    assert payload["diagnostics"]["journal_broker_truth_hits"] == 1
    assert payload["diagnostics"]["journal_market_data_hits"] == 1
    stale_state = datetime.fromisoformat(payload["diagnostics"]["state_broker_truth_last"])
    assert abs((stale_state - stale).total_seconds()) < 1.0

    # Backward compatibility: the synthetic ``[telemetry] pass=1`` line from the
    # other tests proves nothing about either channel, so it supplies no stamp
    # (that is the difference between a real heartbeat and a bare marker).
    monkeypatch.setattr(
        watchdog,
        "_run",
        lambda argv, **kwargs: watchdog.CommandResult(
            0,
            json.dumps(
                {
                    "MESSAGE": "[telemetry] pass=1",
                    "__REALTIME_TIMESTAMP": str(int(telemetry_stamp.timestamp() * 1e6)),
                }
            ),
            "",
            None,
        ),
    )
    bare = watchdog.read_journal_telemetry(unit="financebot")
    assert bare.last_telemetry is not None
    assert bare.broker_truth_last is None
    assert bare.market_data_last is None


def test_legacy_bot_state_mtime_is_the_last_resort_heartbeat(tmp_path, monkeypatch):
    """Without the ISO keys the file mtime still ages truthfully (never greener)."""
    models = tmp_path / "models"
    models.mkdir()
    state_path = models / "bot_state.json"
    state_path.write_text(json.dumps({"anchor_equity": 1000.0}), encoding="utf-8")
    stale = (NOW - timedelta(hours=2)).timestamp()
    os.utime(state_path, (stale, stale))
    monkeypatch.setattr(
        watchdog, "DEFAULT_MARKET_DATA_PATHS", (tmp_path / "no_feature_store",)
    )

    reading = watchdog.read_state_files(models_dir=models)

    assert abs((reading.broker_truth_last - (NOW - timedelta(hours=2))).total_seconds()) < 1.0
    assert abs((reading.market_data_last - (NOW - timedelta(hours=2))).total_seconds()) < 1.0
    assert any("bot_state.json:mtime" in item for item in reading.detail)

    # Stale beats missing, and it is still never "ok" while holding nothing.
    verdict = watchdog.evaluate_health(
        _snap(
            broker_truth_last=reading.broker_truth_last,
            market_data_last=reading.market_data_last,
        )
    )
    assert verdict.healthy is False
    assert verdict.severity == "critical"
    assert "stale_broker_truth" in verdict.reasons


def test_explicit_broker_truth_path_disables_the_legacy_fallback(tmp_path):
    """An operator-supplied artifact is authoritative: no silent substitution."""
    models = tmp_path / "models"
    models.mkdir()
    fresh = datetime.now(timezone.utc)
    (models / "bot_state.json").write_text(
        json.dumps({"last_broker_truth_at": fresh.isoformat()}), encoding="utf-8"
    )
    explicit = models / "operator_truth.json"  # deliberately absent

    reading = watchdog.read_state_files(
        models_dir=models, broker_truth_path=explicit
    )

    assert reading.broker_truth_last is None
