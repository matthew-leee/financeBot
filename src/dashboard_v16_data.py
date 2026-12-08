"""Wave 7 V16 read-only dashboard data layer (SPEC-W7-06g).

Strictly read-only: every SQLite database is opened with
``sqlite3.connect(f"file:{path}?mode=ro", uri=True)`` after an explicit
``path.is_file()`` check, every JSON artifact is loaded with
``Path.read_text``, and nothing here creates, writes, or mutates any file.
The tournament scorecard and graduation gate are reused verbatim so the
dashboard can never disagree with the live-paper gate, and the capital
router wrapper is a pure pass-through to :func:`src.capital_router.allocate_capital`.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from ops.graduation_gate import (
    ENGINE_IDS,
    evaluate_graduation_gate,
    load_inputs_document,
)
from ops.offensive_tournament import build_scorecard
from src.capital_router import VENUE_CAPS, allocate_capital, venue_totals
from src.venues.live import verify_live_arm

__all__ = [
    "DEFAULT_SYSTEMD_UNITS",
    "ENGINE_VENUE",
    "EngineProgress",
    "NEWS_PIPELINE_FRESH_MAX_SECONDS",
    "ONESHOT_SYSTEMD_UNITS",
    "ThresholdProgress",
    "V16DashboardSnapshot",
    "build_operational_alerts",
    "compute_engine_progress",
    "get_systemd_statuses",
    "load_v16_dashboard_snapshot",
    "resolve_dashboard_dir",
    "simulate_capital_allocation",
]


#: Engine -> venue for dual-latch verification (Wave 7 is paper-only).
ENGINE_VENUE: dict[str, str] = {
    "1A": "polymarket",
    "1B": "polymarket",
    "2A": "hyperliquid",
    "2B": "hyperliquid",
    "3": "alpaca",
}

#: Read-only systemd units surfaced in the dashboard header (SPEC-W7-06g/06i/06m).
DEFAULT_SYSTEMD_UNITS: tuple[str, ...] = (
    "financebot",
    "financebot-venues-runner",
    "financebot-venues",
    "financebot-intel.timer",
    "financebot-intel.service",
    "financebot-watchdog.timer",
    "financebot-watchdog.service",
    "financebot-curate.service",
    "financebot-sentiment.service",
)

#: Oneshot systemd units whose health depends on last Result/ExecMainStatus,
#: not ``is-active`` (a passing oneshot is ``inactive`` + ``Result=success``).
ONESHOT_SYSTEMD_UNITS: frozenset[str] = frozenset(
    {
        "financebot-intel.service",
        "financebot-watchdog.service",
        "financebot-curate.service",
        "financebot-sentiment.service",
    }
)

#: Freshness threshold (seconds) matching ``config.MAX_DATA_STALENESS_SECONDS``.
MARKET_DATA_FRESH_MAX_SECONDS: float = 900.0

#: News query pipeline freshness threshold (30 min = 3x the 10-min intel timer).
NEWS_PIPELINE_FRESH_MAX_SECONDS: float = 1800.0


def _finite_or_none(value: Any) -> float | None:
    """Return finite float for numbers or numeric strings, else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _as_int(value: Any, default: int = 0) -> int:
    number = _finite_or_none(value)
    if number is None:
        return int(default)
    return int(number)


def _first_finite(document: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key in document:
            value = _finite_or_none(document.get(key))
            if value is not None:
                return value
    return None


def resolve_dashboard_dir(override: Any = None) -> Path:
    """Resolve the dashboard base directory (read-only, never creates dirs)."""
    if override is not None:
        return Path(override)
    from_env = os.environ.get("FINANCEBOT_DASHBOARD_DIR")
    if from_env:
        return Path(from_env)
    if Path("/opt/financebot/models/graduation_inputs.json").is_file():
        return Path("/opt/financebot")
    return Path(".")


@dataclass(frozen=True)
class ThresholdProgress:
    """One metric vs its hard graduation threshold."""

    metric: str
    current: float | None
    threshold: float
    progress: float
    comparator: str = "ge"
    met: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "progress", max(0.0, min(1.0, float(self.progress))))


@dataclass(frozen=True)
class EngineProgress:
    """Structured per-engine graduation progress (0.0-1.0 overall)."""

    engine_id: str
    verdict: str
    reasons: tuple[str, ...] = ()
    metrics: tuple[ThresholdProgress, ...] = ()
    overall_progress: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasons", tuple(str(r) for r in self.reasons))
        object.__setattr__(
            self, "overall_progress", max(0.0, min(1.0, float(self.overall_progress)))
        )


def _progress_for(
    current: float | None, threshold: float, comparator: str
) -> tuple[float, bool]:
    """Return ``(progress_in_0_to_1, met)`` for one threshold comparison."""
    if current is None:
        return 0.0, False
    if comparator == "le":
        if threshold == 0.0:
            met = current <= 0.0
            return (1.0, True) if met else (0.0, False)
        met = current <= threshold
        progress = 1.0 - (current / threshold)
        return max(0.0, min(1.0, progress)), met
    if threshold == 0.0:
        if comparator == "gt":
            met = current > 0.0
        else:
            met = current >= 0.0
        return (1.0, True) if met else (0.0, False)
    met = current >= threshold if comparator == "ge" else current > threshold
    if threshold > 0:
        progress = current / threshold
    else:
        progress = 1.0 if met else 0.0
    return max(0.0, min(1.0, progress)), met


def _threshold(
    metric: str, current: float | None, threshold: float, comparator: str
) -> ThresholdProgress:
    progress, met = _progress_for(current, threshold, comparator)
    return ThresholdProgress(
        metric=metric,
        current=current,
        threshold=float(threshold),
        progress=progress,
        comparator=comparator,
        met=met,
    )


def compute_engine_progress(
    engines: Any, report: Any
) -> tuple[EngineProgress, ...]:
    """Compute per-engine threshold progress from gate metrics + report."""
    source: Mapping[str, Any] = engines if isinstance(engines, Mapping) else {}
    verdicts: Mapping[str, Any] = {}
    if report is not None:
        try:
            verdicts = dict(report.engines)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 -- defensive; report shape is fixed
            verdicts = {}
    items: list[EngineProgress] = []
    for engine_id in ENGINE_IDS:
        raw = source.get(engine_id) if isinstance(source, Mapping) else None
        metrics: dict[str, Any] = dict(raw) if isinstance(raw, Mapping) else {}
        verdict = verdicts.get(engine_id)
        verdict_str = str(getattr(verdict, "verdict", "CONTINUE_PAPER"))
        reasons = tuple(getattr(verdict, "reasons", ()) or ())
        entries: list[ThresholdProgress] = []
        if engine_id == "1A":
            submitted = _finite_or_none(metrics.get("min_opps"))
            min_opps = max(20.0, submitted) if submitted is not None else 20.0
            entries.append(
                _threshold(
                    "verified_opportunities",
                    _finite_or_none(metrics.get("verified_opportunities")),
                    min_opps,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "days_observed",
                    _finite_or_none(metrics.get("days_observed")),
                    14.0,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "fill_integrity",
                    _finite_or_none(metrics.get("fill_integrity")),
                    0.90,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "net_pnl_usd", _finite_or_none(metrics.get("net_pnl_usd")), 0.0, "gt"
                )
            )
            entries.append(
                _threshold(
                    "unrecovered_leg_failures",
                    _finite_or_none(metrics.get("unrecovered_leg_failures")),
                    0.0,
                    "le",
                )
            )
        elif engine_id == "1B":
            entries.append(
                _threshold(
                    "resolved_contracts",
                    _finite_or_none(metrics.get("resolved_contracts")),
                    40.0,
                    "ge",
                )
            )
            entries.append(
                _threshold("bss", _finite_or_none(metrics.get("bss")), 0.02, "gt")
            )
            entries.append(
                _threshold(
                    "net_pnl_usd", _finite_or_none(metrics.get("net_pnl_usd")), 0.0, "gt"
                )
            )
        elif engine_id == "2A":
            entries.append(
                _threshold(
                    "days_observed",
                    _finite_or_none(metrics.get("days_observed")),
                    21.0,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "hourly_ticks",
                    _finite_or_none(metrics.get("hourly_ticks")),
                    500.0,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "net_annualized_yield",
                    _finite_or_none(metrics.get("net_annualized_yield")),
                    0.12,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "liquidations",
                    _finite_or_none(metrics.get("liquidations")),
                    0.0,
                    "le",
                )
            )
            entries.append(
                _threshold(
                    "max_drawdown",
                    _finite_or_none(metrics.get("max_drawdown")),
                    0.08,
                    "le",
                )
            )
        elif engine_id == "2B":
            entries.append(
                _threshold(
                    "replay_ci_low",
                    _finite_or_none(metrics.get("replay_ci_low")),
                    0.0,
                    "gt",
                )
            )
            completed_raw = metrics.get("replay_completed")
            completed: float | None
            if completed_raw is True:
                completed = 1.0
            elif completed_raw is False:
                completed = 0.0
            else:
                completed = None
            entries.append(_threshold("replay_completed", completed, 1.0, "ge"))
            entries.append(
                _threshold(
                    "live_paper_round_trips",
                    _finite_or_none(metrics.get("live_paper_round_trips")),
                    25.0,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "net_expectancy",
                    _finite_or_none(metrics.get("net_expectancy")),
                    0.0,
                    "gt",
                )
            )
            entries.append(
                _threshold(
                    "max_drawdown",
                    _finite_or_none(metrics.get("max_drawdown")),
                    0.12,
                    "le",
                )
            )
        else:
            entries.append(
                _threshold(
                    "replay_events",
                    _finite_or_none(metrics.get("replay_events")),
                    100.0,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "replay_ci_low",
                    _finite_or_none(metrics.get("replay_ci_low")),
                    0.0,
                    "gt",
                )
            )
            entries.append(
                _threshold(
                    "live_paper_round_trips",
                    _finite_or_none(metrics.get("live_paper_round_trips")),
                    15.0,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "days_observed",
                    _finite_or_none(metrics.get("days_observed")),
                    21.0,
                    "ge",
                )
            )
            entries.append(
                _threshold(
                    "slippage_bps",
                    _finite_or_none(metrics.get("slippage_bps")),
                    25.0,
                    "le",
                )
            )
            entries.append(
                _threshold(
                    "net_pnl_usd", _finite_or_none(metrics.get("net_pnl_usd")), 0.0, "gt"
                )
            )
        overall = (
            sum(item.progress for item in entries) / len(entries)
            if entries
            else 0.0
        )
        items.append(
            EngineProgress(
                engine_id=engine_id,
                verdict=verdict_str,
                reasons=tuple(str(r) for r in reasons),
                metrics=tuple(entries),
                overall_progress=overall,
            )
        )
    return tuple(items)


@dataclass(frozen=True)
class V16DashboardSnapshot:
    """Immutable read-only snapshot powering the V16 command center."""

    base_dir: Path = field(default_factory=lambda: Path("."))
    models_dir: Path = field(default_factory=lambda: Path("models"))
    generated_at: str = ""
    scorecard: Any = None
    ledgers: tuple[Any, ...] = ()
    c_intel_usd: float = 0.0
    c_intel_today_usd: float = 0.0
    c_intel_daily_cap_usd: float = 0.50
    scorecard_sha256: str = ""
    graduation_status: str = "missing"
    graduation_error: str | None = None
    graduation_report: Any = None
    receipt_sha256: str = ""
    verdicts: Mapping[str, str] = field(default_factory=dict)
    engine_progress: tuple[EngineProgress, ...] = ()
    hl_status: str = "missing"
    hl_error: str | None = None
    hl_sleeve_state: tuple[dict[str, Any], ...] = ()
    hl_positions: tuple[dict[str, Any], ...] = ()
    hl_equity_curve: tuple[dict[str, Any], ...] = ()
    hl_sleeve_telemetry: tuple[dict[str, Any], ...] = ()
    pm_positions_status: str = "missing"
    pm_positions_error: str | None = None
    pm_positions: tuple[dict[str, Any], ...] = ()
    scoring_status: str = "missing"
    scoring_error: str | None = None
    scoring_scores: tuple[dict[str, Any], ...] = ()
    scoring_summary: Mapping[str, Any] = field(default_factory=dict)
    blind_log_status: str = "missing"
    blind_log_error: str | None = None
    blind_log_tail: tuple[dict[str, Any], ...] = ()
    pm_market_questions: Mapping[str, str] = field(default_factory=dict)
    venues_runner_status: str = "missing"
    venues_runner_error: str | None = None
    venues_runner_state: Mapping[str, Any] = field(default_factory=dict)
    runner_cycles: int = 0
    hourly_ticks: int = 0
    fill_integrity: float | None = None
    arb_telemetry: Mapping[str, Any] = field(default_factory=dict)
    venue_errors: Mapping[str, Any] = field(default_factory=dict)
    last_cycle_venue_errors: Mapping[str, Any] = field(default_factory=dict)
    last_venue_error_at: Mapping[str, Any] = field(default_factory=dict)
    pending_maker_orders: Mapping[str, Any] = field(default_factory=dict)
    open_carry_by_coin: Mapping[str, Any] = field(default_factory=dict)
    maker_fills_checked: int = 0
    maker_fills_trade_through: int = 0
    hl_cycles: int = 0
    pm_cycles: int = 0
    kalshi_cycles: int = 0
    hl_errors: int = 0
    pm_errors: int = 0
    kalshi_errors: int = 0
    risk_state_status: str = "missing"
    risk_state_error: str | None = None
    risk_state: Mapping[str, Any] = field(default_factory=dict)
    risk_state_name: str | None = None
    high_watermark_equity: float | None = None
    equity_anchor: Any = None
    breaker: Any = None
    portfolio_status: str = "missing"
    portfolio_error: str | None = None
    portfolio_state: Mapping[str, Any] = field(default_factory=dict)
    portfolio_positions: tuple[dict[str, Any], ...] = ()
    portfolio_cash: float | None = None
    portfolio_equity: float | None = None
    equity_curve_status: str = "missing"
    equity_curve_error: str | None = None
    equity_curve: tuple[dict[str, Any], ...] = ()
    replays_status: str = "missing"
    replays_error: str | None = None
    replays: Mapping[str, Any] = field(default_factory=dict)
    replay_files: tuple[str, ...] = ()
    live_arms: tuple[Any, ...] = ()
    systemd_statuses: Mapping[str, str] = field(default_factory=dict)
    check_systemd: bool = False
    market_data_status: str = "missing"
    market_data_source: str | None = None
    market_data_age_seconds: float | None = None
    market_data_fresh: bool = False
    market_data_fresh_count: int = 0
    market_data_symbol_count: int = 0
    news_pipeline_status: str = "missing"
    news_pipeline_healthy: bool = False
    news_pipeline_fresh: bool = False
    news_pipeline_age_seconds: float | None = None
    news_pipeline_updated_at: str | None = None
    news_pipeline_latest_headline_ts: str | None = None
    news_pipeline_total_headlines: int = 0
    news_pipeline_new_headlines: int = 0
    news_pipeline_counts: Mapping[str, int] = field(default_factory=dict)
    news_pipeline_errors: tuple[str, ...] = ()
    news_pipeline_recent_headlines: tuple[dict[str, Any], ...] = ()
    news_pipeline_pm_ai_cached: int = 0
    news_jsonl_bytes: int = 0
    live_headlines_bytes: int = 0
    intel_store_status: str = "missing"
    intel_store_events_count: int = 0
    intel_store_rejected_count: int = 0
    operational_alerts: tuple[dict[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_dir", Path(self.base_dir))
        object.__setattr__(self, "models_dir", Path(self.models_dir))
        object.__setattr__(self, "ledgers", tuple(self.ledgers))
        object.__setattr__(
            self, "verdicts", MappingProxyType(dict(self.verdicts))
        )
        object.__setattr__(self, "engine_progress", tuple(self.engine_progress))
        object.__setattr__(
            self, "hl_sleeve_state", tuple(self.hl_sleeve_state)
        )
        object.__setattr__(self, "hl_positions", tuple(self.hl_positions))
        object.__setattr__(self, "hl_equity_curve", tuple(self.hl_equity_curve))
        object.__setattr__(
            self, "hl_sleeve_telemetry", tuple(self.hl_sleeve_telemetry)
        )
        object.__setattr__(self, "pm_positions", tuple(self.pm_positions))
        object.__setattr__(self, "scoring_scores", tuple(self.scoring_scores))
        object.__setattr__(
            self, "scoring_summary", MappingProxyType(dict(self.scoring_summary))
        )
        object.__setattr__(self, "blind_log_tail", tuple(self.blind_log_tail))
        object.__setattr__(
            self, "pm_market_questions", MappingProxyType(dict(self.pm_market_questions))
        )
        object.__setattr__(
            self, "venues_runner_state", MappingProxyType(dict(self.venues_runner_state))
        )
        object.__setattr__(
            self, "arb_telemetry", MappingProxyType(dict(self.arb_telemetry))
        )
        object.__setattr__(
            self, "venue_errors", MappingProxyType(dict(self.venue_errors))
        )
        object.__setattr__(
            self,
            "last_cycle_venue_errors",
            MappingProxyType(dict(self.last_cycle_venue_errors)),
        )
        object.__setattr__(
            self,
            "last_venue_error_at",
            MappingProxyType(dict(self.last_venue_error_at)),
        )
        object.__setattr__(
            self,
            "pending_maker_orders",
            MappingProxyType(dict(self.pending_maker_orders)),
        )
        object.__setattr__(
            self, "open_carry_by_coin", MappingProxyType(dict(self.open_carry_by_coin))
        )
        object.__setattr__(self, "risk_state", MappingProxyType(dict(self.risk_state)))
        object.__setattr__(
            self, "portfolio_state", MappingProxyType(dict(self.portfolio_state))
        )
        object.__setattr__(
            self, "portfolio_positions", tuple(self.portfolio_positions)
        )
        object.__setattr__(self, "equity_curve", tuple(self.equity_curve))
        object.__setattr__(self, "replays", MappingProxyType(dict(self.replays)))
        object.__setattr__(self, "replay_files", tuple(self.replay_files))
        object.__setattr__(self, "live_arms", tuple(self.live_arms))
        object.__setattr__(
            self, "systemd_statuses", MappingProxyType(dict(self.systemd_statuses))
        )
        object.__setattr__(
            self,
            "news_pipeline_counts",
            MappingProxyType(dict(self.news_pipeline_counts)),
        )
        object.__setattr__(
            self,
            "news_pipeline_errors",
            tuple(str(e) for e in self.news_pipeline_errors),
        )
        object.__setattr__(
            self,
            "news_pipeline_recent_headlines",
            tuple(dict(h) for h in self.news_pipeline_recent_headlines),
        )
        object.__setattr__(
            self, "operational_alerts", tuple(dict(a) for a in self.operational_alerts)
        )

    @property
    def polymarket_positions(self) -> tuple[dict[str, Any], ...]:
        return tuple(self.pm_positions)

    @property
    def polymarket_blind_log(self) -> tuple[dict[str, Any], ...]:
        return tuple(self.blind_log_tail)

    @property
    def runner_state(self) -> Mapping[str, Any]:
        return self.venues_runner_state

    @property
    def scores(self) -> tuple[dict[str, Any], ...]:
        return tuple(self.scoring_scores)

    @property
    def blind_log(self) -> tuple[dict[str, Any], ...]:
        return tuple(self.blind_log_tail)

    @property
    def live_arm_by_engine(self) -> dict[str, Any]:
        return {str(a.engine_id): a for a in self.live_arms}

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_dir": str(self.base_dir),
            "models_dir": str(self.models_dir),
            "generated_at": self.generated_at,
            "c_intel_usd": self.c_intel_usd,
            "c_intel_today_usd": self.c_intel_today_usd,
            "c_intel_daily_cap_usd": self.c_intel_daily_cap_usd,
            "scorecard_sha256": self.scorecard_sha256,
            "graduation_status": self.graduation_status,
            "receipt_sha256": self.receipt_sha256,
            "verdicts": dict(self.verdicts),
            "hl_status": self.hl_status,
            "pm_positions_status": self.pm_positions_status,
            "scoring_status": self.scoring_status,
            "blind_log_status": self.blind_log_status,
            "venues_runner_status": self.venues_runner_status,
            "runner_cycles": self.runner_cycles,
            "hourly_ticks": self.hourly_ticks,
            "fill_integrity": self.fill_integrity,
            "risk_state_status": self.risk_state_status,
            "risk_state_name": self.risk_state_name,
            "portfolio_status": self.portfolio_status,
            "equity_curve_status": self.equity_curve_status,
            "equity_curve_points": len(self.equity_curve),
            "replays_status": self.replays_status,
            "replays": dict(self.replays),
            "live_arms": [
                {
                    "engine_id": str(a.engine_id),
                    "venue": str(a.venue),
                    "armed": bool(a.armed),
                    "reasons": list(a.reasons),
                }
                for a in self.live_arms
            ],
            "engine_progress": [
                {
                    "engine_id": item.engine_id,
                    "verdict": item.verdict,
                    "overall_progress": item.overall_progress,
                    "metrics": [
                        {
                            "metric": m.metric,
                            "current": m.current,
                            "threshold": m.threshold,
                            "progress": m.progress,
                            "comparator": m.comparator,
                            "met": m.met,
                        }
                        for m in item.metrics
                    ],
                }
                for item in self.engine_progress
            ],
            "systemd_statuses": dict(self.systemd_statuses),
            "last_cycle_venue_errors": dict(self.last_cycle_venue_errors),
            "last_venue_error_at": dict(self.last_venue_error_at),
            "market_data_status": self.market_data_status,
            "market_data_source": self.market_data_source,
            "market_data_age_seconds": self.market_data_age_seconds,
            "market_data_fresh": self.market_data_fresh,
            "news_pipeline_status": self.news_pipeline_status,
            "news_pipeline_healthy": self.news_pipeline_healthy,
            "news_pipeline_fresh": self.news_pipeline_fresh,
            "news_pipeline_age_seconds": self.news_pipeline_age_seconds,
            "news_pipeline_updated_at": self.news_pipeline_updated_at,
            "news_pipeline_total_headlines": self.news_pipeline_total_headlines,
            "news_pipeline_counts": dict(self.news_pipeline_counts),
            "news_pipeline_errors": list(self.news_pipeline_errors),
            "news_pipeline_pm_ai_cached": self.news_pipeline_pm_ai_cached,
            "news_jsonl_bytes": self.news_jsonl_bytes,
            "live_headlines_bytes": self.live_headlines_bytes,
            "intel_store_status": self.intel_store_status,
            "intel_store_events_count": self.intel_store_events_count,
            "intel_store_rejected_count": self.intel_store_rejected_count,
            "operational_alerts": list(self.operational_alerts),
        }


def _classify_oneshot_show(stdout: str) -> str:
    """Classify ``systemctl show`` output for a oneshot unit (SPEC-W7-06i)."""
    props: dict[str, str] = {}
    for line in (stdout or "").splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    active_state = props.get("ActiveState", "")
    result = props.get("Result", "")
    exit_status = props.get("ExecMainStatus", "")
    if not active_state and not result:
        return "unknown"
    if active_state == "failed":
        return "failed"
    if result not in ("", "success"):
        return "failed"
    if exit_status not in ("", "0"):
        return "failed"
    if active_state in ("active", "activating"):
        return "active"
    if active_state == "inactive" and result == "success":
        return "ok"
    return active_state or "unknown"


def get_systemd_statuses(units: Any = DEFAULT_SYSTEMD_UNITS) -> dict[str, str]:
    """Return ``{unit: status}`` read-only; ``"unknown"`` on any failure.

    SPEC-W7-06i: oneshot services (``financebot-watchdog.service``,
    ``financebot-curate.service``, ``financebot-sentiment.service``) are
    inspected via ``systemctl show -p ActiveState -p Result -p ExecMainStatus``
    so a healthy completed run reports ``"ok"`` and a failing run reports
    ``"failed"`` instead of being hidden behind an active timer.
    """
    if isinstance(units, str):
        selected: tuple[str, ...] = (units,)
    else:
        try:
            selected = tuple(str(u) for u in list(units))
        except TypeError:
            selected = ()
    statuses: dict[str, str] = {}
    for unit in selected:
        is_oneshot = unit in ONESHOT_SYSTEMD_UNITS
        cmd = (
            [
                "systemctl",
                "show",
                unit,
                "-p",
                "ActiveState",
                "-p",
                "Result",
                "-p",
                "ExecMainStatus",
            ]
            if is_oneshot
            else ["systemctl", "is-active", unit]
        )
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except FileNotFoundError:
            statuses[unit] = "unknown"
            continue
        except subprocess.TimeoutExpired:
            statuses[unit] = "unknown"
            continue
        except Exception:  # noqa: BLE001 -- never raise from a status probe
            statuses[unit] = "unknown"
            continue
        if is_oneshot:
            statuses[unit] = _classify_oneshot_show(result.stdout or "")
        else:
            output = (result.stdout or "").strip().splitlines()
            value = output[0].strip() if output else ""
            statuses[unit] = value if value else "unknown"
    return statuses


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(timezone.utc)


def _load_market_data_freshness(
    base: Path,
    models_dir: Path,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Read-only live market-data freshness probe (SPEC-W7-06i)."""
    snap_path = models_dir / "live_market_snapshot.json"
    snap_status, snap_raw, _ = _read_json_file(snap_path)
    if snap_status == "ok" and isinstance(snap_raw, dict):
        updated = _parse_iso_utc(snap_raw.get("updated_at"))
        if updated is None:
            return {
                "status": "corrupt",
                "source": "live_market_snapshot.json",
                "age_seconds": None,
                "fresh": False,
                "fresh_count": 0,
                "symbol_count": 0,
            }
        snap_age = max(0.0, (now - updated).total_seconds())
        freshest = _finite_or_none(snap_raw.get("freshest_age_seconds"))
        # SPEC-W7-06j: true elapsed age is snapshot age PLUS freshest quote age
        # at write time (never under-reported with max()). When US equities are
        # closed (market_open=False), active polling (snap_age <= 900s) is fresh.
        effective_age = (
            snap_age + max(0.0, freshest) if freshest is not None else snap_age
        )
        fresh_count = _as_int(snap_raw.get("fresh_count"), 0)
        symbol_count = _as_int(snap_raw.get("symbol_count"), 0)
        market_open = snap_raw.get("market_open")
        if market_open is False:
            fresh = snap_age <= MARKET_DATA_FRESH_MAX_SECONDS
            reported_age = snap_age
        else:
            fresh = (effective_age <= MARKET_DATA_FRESH_MAX_SECONDS) and (
                fresh_count > 0
            )
            reported_age = effective_age
        return {
            "status": "ok",
            "source": "live_market_snapshot.json",
            "age_seconds": round(reported_age, 1),
            "fresh": bool(fresh),
            "fresh_count": fresh_count,
            "symbol_count": symbol_count,
        }
    if snap_status == "corrupt":
        return {
            "status": "corrupt",
            "source": "live_market_snapshot.json",
            "age_seconds": None,
            "fresh": False,
            "fresh_count": 0,
            "symbol_count": 0,
        }

    records_path = base / "data" / "feature_store" / "records.jsonl"
    if records_path.is_file():
        try:
            mtime = datetime.fromtimestamp(records_path.stat().st_mtime, tz=timezone.utc)
            age = max(0.0, (now - mtime).total_seconds())
            return {
                "status": "ok",
                "source": "data/feature_store/records.jsonl",
                "age_seconds": round(age, 1),
                "fresh": bool(age <= MARKET_DATA_FRESH_MAX_SECONDS),
                "fresh_count": 0,
                "symbol_count": 0,
            }
        except OSError:
            pass
    return {
        "status": "missing",
        "source": None,
        "age_seconds": None,
        "fresh": False,
        "fresh_count": 0,
        "symbol_count": 0,
    }


def _load_intel_store_health(db_path: Path) -> tuple[str, int, int]:
    """Read-only SQLite probe for ``models/intel_store.db`` (?mode=ro)."""
    if not db_path.is_file():
        return "missing", 0, 0
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        events_cnt = 0
        rejected_cnt = 0
        if "events" in tables:
            row = conn.execute("SELECT COUNT(*) FROM events").fetchone()
            events_cnt = int(row[0]) if row else 0
        if "rejected" in tables:
            row = conn.execute("SELECT COUNT(*) FROM rejected").fetchone()
            rejected_cnt = int(row[0]) if row else 0
        return "ok", events_cnt, rejected_cnt
    except sqlite3.Error:
        return "corrupt", 0, 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _load_recent_headlines_tail(
    path: Path, *, limit: int = 10
) -> tuple[dict[str, Any], ...]:
    """Read-only tail of ``live_headlines.jsonl`` sorted newest-first."""
    if not path.is_file():
        return ()
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ()
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        title = str(obj.get("title") or "").strip()
        if not title:
            continue
        rows.append(
            {
                "timestamp": str(obj.get("timestamp") or obj.get("available_at") or ""),
                "source": str(obj.get("source") or "unknown"),
                "title": title,
                "symbols": list(obj.get("symbols") or []),
                "url": str(obj.get("url") or ""),
            }
        )
    rows.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
    return tuple(rows[: max(1, int(limit))])


def _load_news_pipeline_health(
    base: Path,
    models_dir: Path,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Read-only probe for the 24/7 live news query pipeline (SPEC-W7-06m)."""
    status_path = models_dir / "live_news_status.json"
    raw_status, raw_doc, _ = _read_json_file(status_path)

    fs_dir = base / "data" / "feature_store"
    news_path = fs_dir / "news.jsonl"
    headlines_path = fs_dir / "live_headlines.jsonl"
    try:
        news_bytes = int(news_path.stat().st_size) if news_path.is_file() else 0
    except OSError:
        news_bytes = 0
    try:
        headlines_bytes = (
            int(headlines_path.stat().st_size) if headlines_path.is_file() else 0
        )
    except OSError:
        headlines_bytes = 0

    recent_headlines = _load_recent_headlines_tail(headlines_path, limit=10)
    intel_status, intel_events, intel_rejected = _load_intel_store_health(
        models_dir / "intel_store.db"
    )

    pm_cache_status, pm_cache_doc, _ = _read_json_file(
        models_dir / "pm_ai_estimates_cache.json"
    )
    pm_ai_cached = (
        len(pm_cache_doc)
        if pm_cache_status == "ok" and isinstance(pm_cache_doc, dict)
        else 0
    )

    base_payload: dict[str, Any] = {
        "status": raw_status,
        "healthy": False,
        "raw_healthy": False,
        "fresh": False,
        "age_seconds": None,
        "updated_at": None,
        "latest_headline_ts": None,
        "total_headlines_stored": 0,
        "new_headlines_this_run": 0,
        "counts": {},
        "errors": (),
        "recent_headlines": recent_headlines,
        "pm_ai_cached": pm_ai_cached,
        "news_jsonl_bytes": news_bytes,
        "live_headlines_bytes": headlines_bytes,
        "intel_store_status": intel_status,
        "intel_store_events_count": intel_events,
        "intel_store_rejected_count": intel_rejected,
    }

    if raw_status != "ok" or not isinstance(raw_doc, dict):
        return base_payload

    updated_raw = raw_doc.get("updated_at")
    updated_dt = _parse_iso_utc(updated_raw)
    if updated_dt is None:
        base_payload["status"] = "corrupt"
        return base_payload

    age_seconds = round(max(0.0, (now - updated_dt).total_seconds()), 1)
    fresh = bool(age_seconds <= NEWS_PIPELINE_FRESH_MAX_SECONDS)
    raw_healthy = raw_doc.get("healthy") is True

    raw_counts = raw_doc.get("counts")
    counts: dict[str, int] = {}
    if isinstance(raw_counts, dict):
        for k, v in raw_counts.items():
            counts[str(k)] = _as_int(v, 0)

    raw_errors = raw_doc.get("errors")
    errors: tuple[str, ...] = (
        tuple(str(e) for e in raw_errors if e)
        if isinstance(raw_errors, (list, tuple))
        else ()
    )

    latest_hl = raw_doc.get("latest_headline_ts")
    latest_hl_str = str(latest_hl) if isinstance(latest_hl, str) and latest_hl else None

    overall_healthy = bool(raw_healthy and fresh and news_bytes > 0)
    base_payload.update(
        {
            "status": "ok",
            "healthy": overall_healthy,
            "raw_healthy": raw_healthy,
            "fresh": fresh,
            "age_seconds": age_seconds,
            "updated_at": str(updated_raw),
            "latest_headline_ts": latest_hl_str,
            "total_headlines_stored": _as_int(
                raw_doc.get("total_headlines_stored"), 0
            ),
            "new_headlines_this_run": _as_int(
                raw_doc.get("new_headlines_this_run"), 0
            ),
            "counts": counts,
            "errors": errors,
        }
    )
    return base_payload


def build_operational_alerts(
    *,
    systemd_statuses: Mapping[str, str],
    check_systemd: bool,
    risk_state_name: str | None,
    market_data: Mapping[str, Any],
    last_cycle_venue_errors: Mapping[str, Any],
    news_pipeline: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], ...]:
    """Plain-English operational alerts so nothing fails silently (SPEC-W7-06i/06m)."""
    alerts: list[dict[str, str]] = []
    if check_systemd:
        if systemd_statuses.get("financebot") not in (None, "active"):
            alerts.append(
                {
                    "severity": "critical",
                    "code": "bot_not_active",
                    "title": "Main stock bot is not running",
                    "detail": f"financebot status is {systemd_statuses.get('financebot', 'unknown')}.",
                }
            )
        if systemd_statuses.get("financebot-intel.timer") not in (None, "active"):
            alerts.append(
                {
                    "severity": "warning",
                    "code": "intel_timer_not_active",
                    "title": "10-minute live news timer is not active",
                    "detail": f"financebot-intel.timer status is {systemd_statuses.get('financebot-intel.timer', 'unknown')}.",
                }
            )
        if systemd_statuses.get("financebot-intel.service") == "failed":
            alerts.append(
                {
                    "severity": "critical",
                    "code": "intel_collector_failed",
                    "title": "Live news collector failed on its last run",
                    "detail": "Check financebot-intel.service logs and Tab 05D for per-source feed errors.",
                }
            )
        if systemd_statuses.get("financebot-watchdog.service") == "failed":
            alerts.append(
                {
                    "severity": "critical",
                    "code": "watchdog_failed",
                    "title": "5-minute health check (watchdog) is failing",
                    "detail": "The dead-man's-switch detected missing heartbeat, stale broker truth, or stale market prices.",
                }
            )
        if systemd_statuses.get("financebot-curate.service") == "failed":
            alerts.append(
                {
                    "severity": "warning",
                    "code": "curator_failed",
                    "title": "Weekly stock-picker failed on its last run",
                    "detail": "The bot safely kept the previous stock list, but the weekly refresh needs attention.",
                }
            )
        if systemd_statuses.get("financebot-sentiment.service") == "failed":
            alerts.append(
                {
                    "severity": "warning",
                    "code": "sentiment_failed",
                    "title": "Daily market-mood check failed on its last run",
                    "detail": "Check financebot-sentiment.service logs for details.",
                }
            )
    if risk_state_name == "KILL_PROCESS":
        alerts.append(
            {
                "severity": "critical",
                "code": "risk_kill",
                "title": "Emergency stop (KILL_PROCESS) is active",
                "detail": "Trading is halted pending operator inspection and reset.",
            }
        )
    elif risk_state_name == "FREEZE_NEW_ENTRIES":
        age = market_data.get("age_seconds")
        stale_note = (
            f" Stock price data is {int(age // 60)}m old."
            if isinstance(age, (int, float)) and not market_data.get("fresh")
            else ""
        )
        alerts.append(
            {
                "severity": "warning",
                "code": "risk_freeze",
                "title": "Main stock bot paused new buys (exits only)",
                "detail": f"Risk state is FREEZE_NEW_ENTRIES.{stale_note}",
            }
        )
    if market_data.get("status") in ("ok", "corrupt") and not market_data.get("fresh"):
        age = market_data.get("age_seconds")
        age_text = (
            f"{age / 3600.0:.1f}h old"
            if isinstance(age, (int, float)) and age >= 3600
            else (f"{int(age // 60)}m old" if isinstance(age, (int, float)) else "unreadable")
        )
        alerts.append(
            {
                "severity": "critical" if market_data.get("status") == "corrupt" else "warning",
                "code": "stale_market_data",
                "title": f"Stock price data is stale ({age_text})",
                "detail": f"Source: {market_data.get('source') or 'unknown'} (freshness limit is 15 min).",
            }
        )
    active_venue_errs = {
        str(k): int(v)
        for k, v in (last_cycle_venue_errors or {}).items()
        if isinstance(v, (int, float)) and int(v) > 0
    }
    if active_venue_errs:
        summary = ", ".join(f"{k}: {v}" for k, v in sorted(active_venue_errs.items()))
        alerts.append(
            {
                "severity": "warning",
                "code": "venue_cycle_errors",
                "title": "Side-venue runner hit errors on the latest cycle",
                "detail": f"Errors on last cycle -> {summary}.",
            }
        )
    if news_pipeline is not None:
        np_status = str(news_pipeline.get("status") or "missing")
        if np_status == "corrupt":
            alerts.append(
                {
                    "severity": "critical",
                    "code": "news_pipeline_corrupt",
                    "title": "Live news status report is unreadable",
                    "detail": "models/live_news_status.json is corrupt or missing updated_at.",
                }
            )
        elif np_status == "missing" and check_systemd:
            alerts.append(
                {
                    "severity": "critical",
                    "code": "news_pipeline_missing",
                    "title": "Live news pipeline has not reported yet",
                    "detail": "models/live_news_status.json is missing; run financebot-intel.service.",
                }
            )
        elif np_status == "ok":
            if news_pipeline.get("raw_healthy") is False:
                errs = news_pipeline.get("errors") or ()
                err_txt = "; ".join(str(e) for e in list(errs)[:2]) if errs else "one or more required feeds returned 0 items"
                alerts.append(
                    {
                        "severity": "critical",
                        "code": "news_pipeline_unhealthy",
                        "title": "Live news query pipeline is unhealthy",
                        "detail": f"Last collector pass failed health checks: {err_txt}.",
                    }
                )
            elif news_pipeline.get("errors"):
                errs = news_pipeline.get("errors") or ()
                err_txt = "; ".join(str(e) for e in list(errs)[:2])
                alerts.append(
                    {
                        "severity": "warning",
                        "code": "news_pipeline_errors",
                        "title": f"Live news collector reported {len(list(errs))} error(s)",
                        "detail": f"Latest collector pass logged errors: {err_txt}.",
                    }
                )
            if int(news_pipeline.get("news_jsonl_bytes") or 0) <= 0:
                alerts.append(
                    {
                        "severity": "critical",
                        "code": "news_store_empty",
                        "title": "Live news store (news.jsonl) is empty",
                        "detail": "data/feature_store/news.jsonl is 0 bytes; trading startup will block until repopulated.",
                    }
                )
            if not news_pipeline.get("fresh"):
                np_age = news_pipeline.get("age_seconds")
                np_age_txt = (
                    f"{np_age / 3600.0:.1f}h old"
                    if isinstance(np_age, (int, float)) and np_age >= 3600
                    else (f"{int(np_age // 60)}m old" if isinstance(np_age, (int, float)) else "unknown age")
                )
                alerts.append(
                    {
                        "severity": "warning",
                        "code": "news_pipeline_stale",
                        "title": f"Live news feed is stale ({np_age_txt})",
                        "detail": "Expected a fresh collector pass every 10 minutes (alert threshold: 30 min).",
                    }
                )
    return tuple(alerts)


def _read_json_file(path: Path) -> tuple[str, Any, str | None]:
    """Read one JSON file; missing/corrupt are explicit statuses."""
    if not path.is_file():
        return "missing", None, None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return "corrupt", None, f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001 -- defensive
        return "corrupt", None, f"{type(exc).__name__}: {exc}"
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        return "corrupt", None, f"{type(exc).__name__}: {exc}"
    return "ok", document, None


def _readonly_connect(path: Path) -> sqlite3.Connection:
    """Open one SQLite database strictly read-only (caller checks is_file)."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    connection.row_factory = sqlite3.Row
    return connection


def _rows(connection: sqlite3.Connection, query: str, fallback: str) -> list[dict[str, Any]]:
    try:
        fetched = connection.execute(query).fetchall()
    except sqlite3.Error:
        if fallback and fallback != query:
            fetched = connection.execute(fallback).fetchall()
        else:
            raise
    rows: list[dict[str, Any]] = []
    for row in fetched:
        rows.append({key: row[key] for key in row.keys()})
    return rows


def _empty_db_payload() -> dict[str, Any]:
    return {"status": "missing", "error": None, "rows": []}


def _load_hl_db(path: Path) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "status": "missing",
        "error": None,
        "sleeve_state": (),
        "positions": (),
        "equity_curve": (),
        "telemetry": (),
    }
    if not path.is_file():
        return empty
    connection: sqlite3.Connection | None = None
    try:
        connection = _readonly_connect(path)
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        sleeve: list[dict[str, Any]] = []
        positions: list[dict[str, Any]] = []
        curve: list[dict[str, Any]] = []
        telemetry: list[dict[str, Any]] = []
        if "hl_sleeve_state" in tables:
            sleeve = _rows(
                connection,
                "SELECT * FROM hl_sleeve_state ORDER BY sleeve",
                "SELECT * FROM hl_sleeve_state",
            )
        if "hl_positions" in tables:
            positions = _rows(
                connection,
                "SELECT * FROM hl_positions ORDER BY sleeve, coin",
                "SELECT * FROM hl_positions",
            )
        if "hl_equity_curve" in tables:
            curve = _rows(
                connection,
                "SELECT * FROM hl_equity_curve ORDER BY ts, sleeve",
                "SELECT * FROM hl_equity_curve",
            )
        if "hl_sleeve_telemetry" in tables:
            telemetry = _rows(
                connection,
                "SELECT * FROM hl_sleeve_telemetry ORDER BY ts, sleeve, metric",
                "SELECT * FROM hl_sleeve_telemetry",
            )
        return {
            "status": "ok",
            "error": None,
            "sleeve_state": tuple(sleeve),
            "positions": tuple(positions),
            "equity_curve": tuple(curve),
            "telemetry": tuple(telemetry),
        }
    except sqlite3.Error as exc:
        return {
            "status": "corrupt",
            "error": f"{type(exc).__name__}: {exc}",
            "sleeve_state": (),
            "positions": (),
            "equity_curve": (),
            "telemetry": (),
        }
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass


def _load_pm_positions(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"status": "missing", "error": None, "rows": ()}
    connection: sqlite3.Connection | None = None
    try:
        connection = _readonly_connect(path)
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        rows: list[dict[str, Any]] = []
        if "_positions" in tables:
            rows = _rows(
                connection,
                "SELECT * FROM _positions ORDER BY opened_at",
                "SELECT * FROM _positions",
            )
        return {"status": "ok", "error": None, "rows": tuple(rows)}
    except sqlite3.Error as exc:
        return {
            "status": "corrupt",
            "error": f"{type(exc).__name__}: {exc}",
            "rows": (),
        }
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass


def _scoring_summary(rows: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    count = len(rows)
    total_pnl = 0.0
    brier_values: list[float] = []
    total_intel = 0.0
    for row in rows:
        pnl = _finite_or_none(row.get("paper_pnl"))
        if pnl is None:
            pnl = _finite_or_none(row.get("paper_pnl_usd"))
        if pnl is None:
            pnl = _finite_or_none(row.get("pnl"))
        if pnl is not None:
            total_pnl += pnl
        brier = _finite_or_none(row.get("brier_skill"))
        if brier is not None:
            brier_values.append(brier)
        intel = _finite_or_none(row.get("intel_cost"))
        if intel is None:
            intel = _finite_or_none(row.get("intel_cost_usd"))
        if intel is not None:
            total_intel += intel
    average = sum(brier_values) / len(brier_values) if brier_values else 0.0
    return {
        "scores_count": count,
        "scores_sum_pnl": total_pnl,
        "scores_avg_brier_skill": average,
        "scores_sum_intel_cost": total_intel,
    }


def _load_scoring(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {
            "status": "missing",
            "error": None,
            "rows": (),
            "summary": _scoring_summary(()),
        }
    connection: sqlite3.Connection | None = None
    try:
        connection = _readonly_connect(path)
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        rows: list[dict[str, Any]] = []
        if "scores" in tables:
            rows = _rows(connection, "SELECT * FROM scores", "")
        packed = tuple(rows)
        return {
            "status": "ok",
            "error": None,
            "rows": packed,
            "summary": _scoring_summary(packed),
        }
    except sqlite3.Error as exc:
        return {
            "status": "corrupt",
            "error": f"{type(exc).__name__}: {exc}",
            "rows": (),
            "summary": _scoring_summary(()),
        }
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass


def _load_jsonl_tail(path: Path, limit: int = 50) -> dict[str, Any]:
    if not path.is_file():
        return {"status": "missing", "error": None, "rows": (), "questions": {}}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "status": "corrupt",
            "error": f"{type(exc).__name__}: {exc}",
            "rows": (),
            "questions": {},
        }
    except Exception as exc:  # noqa: BLE001 -- defensive
        return {
            "status": "corrupt",
            "error": f"{type(exc).__name__}: {exc}",
            "rows": (),
            "questions": {},
        }
    entries: list[dict[str, Any]] = []
    questions: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            entries.append(dict(parsed))
            market = parsed.get("market")
            if isinstance(market, dict):
                mid = str(market.get("market_id", "")).strip()
                q = str(market.get("question", "")).strip()
                if mid and q:
                    questions[mid] = q
    if limit > 0:
        entries = entries[-limit:]
    return {"status": "ok", "error": None, "rows": tuple(entries), "questions": questions}


def _load_equity_curve(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"status": "missing", "error": None, "rows": ()}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "status": "corrupt",
            "error": f"{type(exc).__name__}: {exc}",
            "rows": (),
        }
    except Exception as exc:  # noqa: BLE001 -- defensive
        return {
            "status": "corrupt",
            "error": f"{type(exc).__name__}: {exc}",
            "rows": (),
        }
    points: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        equity = _finite_or_none(parsed.get("equity"))
        if equity is None:
            equity = _finite_or_none(parsed.get("equity_usd"))
        stamp = parsed.get("ts")
        if stamp is None:
            stamp = parsed.get("timestamp")
        points.append(
            {"ts": str(stamp) if stamp is not None else "", "equity": equity}
        )
    return {"status": "ok", "error": None, "rows": tuple(points)}


def _summarize_portfolio(document: Mapping[str, Any]) -> tuple[tuple[dict[str, Any], ...], float | None, float | None]:
    positions: list[dict[str, Any]] = []
    fifo = document.get("fifo")
    if isinstance(fifo, Mapping):
        for symbol, lots in fifo.items():
            lot_rows: list[dict[str, Any]] = []
            total_qty = 0.0
            weighted = 0.0
            if isinstance(lots, list):
                for lot in lots:
                    if isinstance(lot, (list, tuple)) and len(lot) >= 2:
                        qty = _finite_or_none(lot[0])
                        price = _finite_or_none(lot[1])
                    elif isinstance(lot, Mapping):
                        qty = _finite_or_none(lot.get("qty", lot.get("quantity")))
                        price = _finite_or_none(lot.get("price", lot.get("avg_price")))
                    else:
                        qty, price = None, None
                    if qty is not None and price is not None:
                        lot_rows.append({"qty": qty, "price": price})
                        total_qty += qty
                        weighted += qty * price
            avg_price = weighted / total_qty if total_qty > 0 else 0.0
            # SPEC-W7-06j: exclude closed/sub-dust FIFO lots (<= 1e-4 shares) so
            # Tab 4 only displays real open US stock holdings.
            if abs(total_qty) <= 1e-4:
                continue
            positions.append(
                {
                    "symbol": str(symbol),
                    "quantity": total_qty,
                    "open_qty": total_qty,
                    "avg_price": avg_price,
                    "lots": lot_rows,
                }
            )
    positions.sort(key=lambda row: str(row.get("symbol", "")))
    raw_positions = document.get("positions")
    if isinstance(raw_positions, list):
        for item in raw_positions:
            if isinstance(item, Mapping):
                positions.append(dict(item))
    elif isinstance(raw_positions, Mapping):
        for symbol, value in raw_positions.items():
            if isinstance(value, Mapping):
                entry = dict(value)
                entry.setdefault("symbol", str(symbol))
                positions.append(entry)
    cash = _first_finite(document, ("cash", "cash_usd", "cash_withdrawable"))
    equity = _first_finite(
        document, ("equity", "equity_usd", "current_equity", "equity_basis")
    )
    return tuple(positions), cash, equity


def _resolve_replay_files(base_dir: Path, replays_dir: Any) -> list[Path]:
    if replays_dir is None:
        default_dir = Path(base_dir) / "artifacts" / "research"
        if default_dir.is_dir():
            return sorted(default_dir.glob("*.json"))
        return []
    text = str(replays_dir)
    if "*" in text or "?" in text or "[" in text:
        pattern_path = Path(text)
        parent = pattern_path.parent
        name = pattern_path.name
        if parent.is_dir() and name:
            return sorted(parent.glob(name))
        return []
    candidate = Path(replays_dir)
    if candidate.is_file():
        return [candidate]
    if candidate.is_dir():
        return sorted(candidate.glob("*.json"))
    return []


def _find_replay_section(document: Any, engine_id: str) -> Mapping[str, Any] | None:
    if isinstance(document, list):
        for item in document:
            if isinstance(item, Mapping):
                found = _find_replay_section(item, engine_id)
                if found is not None:
                    return found
        return None
    if not isinstance(document, Mapping):
        return None
    for key in (engine_id, f"replay_{engine_id.lower()}", f"engine_{engine_id.lower()}"):
        value = document.get(key)
        if isinstance(value, Mapping):
            return value
    engines = document.get("engines")
    if isinstance(engines, Mapping):
        value = engines.get(engine_id)
        if isinstance(value, Mapping):
            return value
    if engine_id == "2B":
        for key in ("hl_tsmom", "hl", "hl_tsmom_replay"):
            value = document.get(key)
            if isinstance(value, Mapping):
                return value
        if "trade_count" in document or "net_expectancy_usd" in document:
            return document
    if engine_id == "3":
        for key in ("alpaca_catalyst", "catalyst", "engine_3_replay"):
            value = document.get(key)
            if isinstance(value, Mapping):
                return value
        if "replay_events" in document or "trading_net_pnl_usd" in document:
            return document
    reports = document.get("reports")
    if isinstance(reports, (list, tuple)):
        for report in reports:
            if isinstance(report, Mapping) and str(
                report.get("engine_id", report.get("engine", ""))
            ) == engine_id:
                return report
    return None


def _normalize_replay_summary(
    engine_id: str,
    section: Mapping[str, Any],
    document: Any,
    source_file: Path,
) -> dict[str, Any]:
    fields: dict[str, Any] = dict(section)
    nested: Any = fields.get("graduation_replay_fields")
    if not isinstance(nested, Mapping):
        nested = fields.get("graduation_fields")
    if isinstance(nested, Mapping):
        merged = dict(fields)
        merged.update(dict(nested))
        fields = merged
    provenance_raw = fields.get("data_provenance")
    if provenance_raw is None and isinstance(document, Mapping):
        provenance_raw = document.get("data_provenance")
    verified_raw = fields.get("real_market_verified")
    if verified_raw is None and isinstance(document, Mapping):
        verified_raw = document.get("real_market_verified")
    provenance_str = (
        str(provenance_raw) if isinstance(provenance_raw, str) else None
    )
    summary: dict[str, Any] = {
        "engine_id": engine_id,
        "source_file": str(source_file),
        "data_provenance": provenance_str,
        "real_market_verified": bool(
            verified_raw is True and provenance_str == "real_market_history"
        ),
    }
    for key, value in fields.items():
        if key in ("trades", "real_market_verified", "data_provenance"):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            summary[str(key)] = value
        elif key in ("coins", "what_remains_unproven"):
            summary[str(key)] = value
    if isinstance(fields.get("reproducibility_sha256"), str):
        summary["reproducibility_sha256"] = str(
            fields["reproducibility_sha256"]
        )
    elif isinstance(document, Mapping) and isinstance(
        document.get("reproducibility_sha256"), str
    ):
        summary["reproducibility_sha256"] = str(
            document["reproducibility_sha256"]
        )
    return summary


def _load_replays(base_dir: Path, replays_dir: Any) -> dict[str, Any]:
    files = _resolve_replay_files(base_dir, replays_dir)
    if not files:
        return {"status": "missing", "error": None, "replays": {}, "files": ()}
    summaries: dict[str, Any] = {}
    parsed_ok = False
    last_error: str | None = None
    parsed_files: list[str] = []
    for candidate in files:
        status, document, error = _read_json_file(candidate)
        if status != "ok":
            last_error = error or last_error
            continue
        parsed_ok = True
        parsed_files.append(str(candidate))
        for engine_id in ("2B", "3"):
            section = _find_replay_section(document, engine_id)
            if section is not None:
                candidate_summary = _normalize_replay_summary(
                    engine_id, section, document, candidate
                )
                existing = summaries.get(engine_id)
                if existing is None or (
                    candidate_summary["real_market_verified"] is True
                    or existing.get("real_market_verified") is not True
                ):
                    summaries[engine_id] = candidate_summary
    if not parsed_ok:
        return {
            "status": "corrupt",
            "error": last_error,
            "replays": summaries,
            "files": tuple(parsed_files),
        }
    return {
        "status": "ok",
        "error": None,
        "replays": summaries,
        "files": tuple(parsed_files),
    }


def simulate_capital_allocation(
    equity_usd: Any,
    *,
    regime_throttle: Any = 1.0,
    alpaca_graduated: bool = False,
    g_hat_28d: Any = None,
    drawdowns: Any = None,
) -> dict[str, Any]:
    """Simulate one capital-router allocation (pure, fail-closed)."""
    allocation = allocate_capital(
        equity_usd,
        g_hat_28d=g_hat_28d,
        drawdowns=drawdowns,
        regime_throttle=regime_throttle,
        alpaca_graduated=alpaca_graduated,
    )
    totals = venue_totals(allocation.weights)
    venue_total_map = {
        "PM": float(totals.get("PM", 0.0)),
        "HL": float(totals.get("HL", 0.0)),
        "Alpaca": float(totals.get("Alpaca", 0.0)),
        "Reserve": float(allocation.weights.get("reserve", 0.0)),
    }
    caps = dict(VENUE_CAPS)
    weights = dict(allocation.weights)
    allocations = dict(allocation.allocations_usd)
    return {
        "equity_usd": float(allocation.equity_usd),
        "tier": str(allocation.tier),
        "weights": weights,
        "allocations_usd": allocations,
        "usd_allocations": dict(allocations),
        "venue_totals": venue_total_map,
        "totals": dict(venue_total_map),
        "venue_caps": caps,
        "hard_caps": dict(caps),
        "demoted_sleeves": tuple(allocation.demoted_sleeves),
        "sgov_idle_cash_enabled": bool(allocation.sgov_idle_cash_enabled),
        "alpaca_paper_active": bool(allocation.alpaca_paper_active),
        "alpaca_live_active": bool(allocation.alpaca_live_active),
        "regime_throttle": float(allocation.regime_throttle),
    }


def load_v16_dashboard_snapshot(
    base_dir: Any,
    *,
    replays_dir: Any = None,
    check_systemd: bool = False,
) -> V16DashboardSnapshot:
    """Load every Wave 7 artifact read-only into one snapshot.

    Missing or corrupt inputs never raise: each section carries an
    explicit ``missing`` / ``corrupt`` / ``ok`` status and empty payload.
    """
    base = Path(base_dir)
    models_dir = base / "models"
    generated_at = datetime.now(timezone.utc).isoformat()

    scorecard = build_scorecard(models_dir)
    ledgers = tuple(scorecard.ledgers)
    c_intel = float(scorecard.c_intel_usd)
    scorecard_sha = str(scorecard.scorecard_sha256)

    grad_path = models_dir / "graduation_inputs.json"
    graduation_status = "missing"
    graduation_error: str | None = None
    engines: dict[str, Any] = {}
    if not grad_path.is_file():
        graduation_status = "missing"
        graduation_error = None
        engines = {}
    else:
        try:
            loaded = load_inputs_document(grad_path)
            engines = dict(loaded)
            graduation_status = "ok"
            graduation_error = None
        except Exception as exc:  # noqa: BLE001 -- corrupt inputs stay explicit
            graduation_status = "corrupt"
            graduation_error = f"{type(exc).__name__}: {exc}"
            engines = {}
    report = evaluate_graduation_gate(engines)
    receipt = str(report.receipt_sha256)
    verdicts = {str(eid): str(report.engines[eid].verdict) for eid in ENGINE_IDS}
    progress = compute_engine_progress(engines, report)

    hl = _load_hl_db(models_dir / "hl_paper.db")
    pm = _load_pm_positions(models_dir / "polymarket_positions.db")
    scoring = _load_scoring(models_dir / "scoring.db")
    blind = _load_jsonl_tail(models_dir / "polymarket_blind_log.jsonl", limit=50)

    runner_status = "missing"
    runner_error: str | None = None
    runner_state: dict[str, Any] = {}
    runner_cycles = 0
    hourly_ticks = 0
    fill_integrity: float | None = None
    arb_telemetry: dict[str, Any] = {}
    venue_errors: dict[str, Any] = {}
    last_cycle_venue_errors: dict[str, Any] = {}
    last_venue_error_at: dict[str, Any] = {}
    pending_orders: dict[str, Any] = {}
    open_carry: dict[str, Any] = {}
    maker_checked = 0
    maker_through = 0
    hl_cycles = 0
    pm_cycles = 0
    kalshi_cycles = 0
    hl_errors = 0
    pm_errors = 0
    kalshi_errors = 0
    runner_raw_status, runner_raw, runner_raw_error = _read_json_file(
        models_dir / "venues_runner_state.json"
    )
    if runner_raw_status == "ok" and isinstance(runner_raw, dict):
        runner_status = "ok"
        runner_error = None
        runner_state = dict(runner_raw)
        hl_section = runner_state.get("hl")
        hl_section = hl_section if isinstance(hl_section, dict) else {}
        pm_section = runner_state.get("pm")
        pm_section = pm_section if isinstance(pm_section, dict) else {}
        kalshi_section = runner_state.get("kalshi")
        kalshi_section = kalshi_section if isinstance(kalshi_section, dict) else {}
        raw_errors = runner_state.get("venue_errors")
        venue_errors = dict(raw_errors) if isinstance(raw_errors, dict) else {}
        raw_cycle_errors = runner_state.get("last_cycle_venue_errors")
        last_cycle_venue_errors = (
            dict(raw_cycle_errors) if isinstance(raw_cycle_errors, dict) else {}
        )
        raw_last_err_at = runner_state.get("last_venue_error_at")
        last_venue_error_at = (
            dict(raw_last_err_at) if isinstance(raw_last_err_at, dict) else {}
        )
        runner_cycles = _as_int(runner_state.get("cycles"), 0)
        if "hourly_ticks" in hl_section:
            hourly_ticks = _as_int(hl_section.get("hourly_ticks"), 0)
        else:
            hourly_ticks = _as_int(hl_section.get("funding_points"), 0)
        direct_fill = _finite_or_none(pm_section.get("fill_integrity"))
        maker_checked = _as_int(pm_section.get("maker_fills_checked"), 0)
        maker_through = _as_int(pm_section.get("maker_fills_trade_through"), 0)
        if direct_fill is not None:
            fill_integrity = direct_fill
        elif maker_checked > 0:
            fill_integrity = maker_through / maker_checked
        else:
            fill_integrity = None
        raw_arb = pm_section.get("arb")
        arb_telemetry = dict(raw_arb) if isinstance(raw_arb, dict) else {}
        raw_pending = pm_section.get("pending_maker_orders")
        pending_orders = dict(raw_pending) if isinstance(raw_pending, dict) else {}
        raw_carry = hl_section.get("open_carry_by_coin")
        open_carry = dict(raw_carry) if isinstance(raw_carry, dict) else {}
        hl_cycles = _as_int(hl_section.get("cycles"), 0)
        pm_cycles = _as_int(pm_section.get("cycles"), 0)
        kalshi_cycles = _as_int(kalshi_section.get("cycles"), 0)
        hl_errors = _as_int(hl_section.get("errors"), 0)
        pm_errors = _as_int(pm_section.get("errors"), 0)
        kalshi_errors = _as_int(kalshi_section.get("errors"), 0)
        if not venue_errors:
            venue_errors = {
                "hyperliquid": hl_errors,
                "polymarket": pm_errors,
                "kalshi": kalshi_errors,
            }
    elif runner_raw_status == "corrupt":
        runner_status = "corrupt"
        runner_error = runner_raw_error
        runner_state = {}
    else:
        runner_status = "missing"
        runner_error = None
        runner_state = {}

    risk_status, risk_raw, risk_error = _read_json_file(models_dir / "risk_state.json")
    risk_state: dict[str, Any] = {}
    risk_name: str | None = None
    high_watermark: float | None = None
    equity_anchor: Any = None
    breaker: Any = None
    risk_final_status = risk_status
    risk_final_error = risk_error
    if risk_status == "ok" and isinstance(risk_raw, dict):
        risk_state = dict(risk_raw)
        state_value = risk_state.get("state")
        risk_name = str(state_value) if isinstance(state_value, str) else None
        high_watermark = _finite_or_none(risk_state.get("high_watermark_equity"))
        equity_anchor = risk_state.get("equity_anchor")
        breaker = risk_state.get("breaker")
    elif risk_status == "corrupt":
        risk_final_status = "corrupt"
    else:
        risk_final_status = "missing"
        risk_state = {}

    portfolio_status_raw, portfolio_raw, portfolio_error = _read_json_file(
        models_dir / "portfolio_state.json"
    )
    portfolio_state: dict[str, Any] = {}
    portfolio_positions: tuple[dict[str, Any], ...] = ()
    portfolio_cash: float | None = None
    portfolio_equity: float | None = None
    portfolio_final_status = portfolio_status_raw
    portfolio_final_error = portfolio_error
    if portfolio_status_raw == "ok" and isinstance(portfolio_raw, dict):
        portfolio_state = dict(portfolio_raw)
        portfolio_positions, portfolio_cash, portfolio_equity = _summarize_portfolio(
            portfolio_state
        )
    elif portfolio_status_raw == "corrupt":
        portfolio_final_status = "corrupt"
    else:
        portfolio_final_status = "missing"
        portfolio_state = {}

    curve = _load_equity_curve(models_dir / "equity_curve.jsonl")

    replays_payload = _load_replays(base, replays_dir)

    live_arms: list[Any] = []
    for engine_id in ENGINE_IDS:
        venue = ENGINE_VENUE[engine_id]
        arm_path = models_dir / "live_arm" / f"{engine_id}.json"
        try:
            verification = verify_live_arm(
                engine_id,
                venue,
                arm_file_path=arm_path,
                graduation_receipt=report,
            )
        except Exception as exc:  # noqa: BLE001 -- arms must never raise
            from src.venues.live import LiveArmVerification

            verification = LiveArmVerification(
                armed=False,
                reasons=(f"verification crashed: {type(exc).__name__}: {exc}",),
                engine_id=engine_id,
                venue=venue,
            )
        live_arms.append(verification)

    systemd: dict[str, str] = {}
    if check_systemd:
        systemd = get_systemd_statuses(DEFAULT_SYSTEMD_UNITS)

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.date().isoformat()
    c_intel_today = 0.0
    c_intel_daily_cap: float | None = None
    for led in ledgers:
        extra = getattr(led, "extra", None) or {}
        if not isinstance(extra, Mapping):
            continue
        if extra.get("latest_budget_day") == today_str:
            day_spent = _finite_or_none(extra.get("latest_day_spent_usd"))
            if day_spent is not None:
                c_intel_today += day_spent
        lim = _finite_or_none(extra.get("daily_limit_usd"))
        if lim is not None and lim > 0.0:
            c_intel_daily_cap = (c_intel_daily_cap or 0.0) + lim
    if c_intel_daily_cap is None:
        c_intel_daily_cap = 0.50

    market_data = _load_market_data_freshness(
        base, models_dir, now=now_utc
    )
    news_pipeline = _load_news_pipeline_health(
        base, models_dir, now=now_utc
    )
    operational_alerts = build_operational_alerts(
        systemd_statuses=systemd,
        check_systemd=bool(check_systemd),
        risk_state_name=risk_name,
        market_data=market_data,
        last_cycle_venue_errors=last_cycle_venue_errors,
        news_pipeline=news_pipeline,
    )

    return V16DashboardSnapshot(
        base_dir=base,
        models_dir=models_dir,
        generated_at=generated_at,
        scorecard=scorecard,
        ledgers=ledgers,
        c_intel_usd=c_intel,
        c_intel_today_usd=c_intel_today,
        c_intel_daily_cap_usd=c_intel_daily_cap,
        scorecard_sha256=scorecard_sha,
        graduation_status=graduation_status,
        graduation_error=graduation_error,
        graduation_report=report,
        receipt_sha256=receipt,
        verdicts=verdicts,
        engine_progress=progress,
        hl_status=str(hl["status"]),
        hl_error=hl["error"],
        hl_sleeve_state=tuple(hl["sleeve_state"]),
        hl_positions=tuple(hl["positions"]),
        hl_equity_curve=tuple(hl["equity_curve"]),
        hl_sleeve_telemetry=tuple(hl["telemetry"]),
        pm_positions_status=str(pm["status"]),
        pm_positions_error=pm["error"],
        pm_positions=tuple(pm["rows"]),
        scoring_status=str(scoring["status"]),
        scoring_error=scoring["error"],
        scoring_scores=tuple(scoring["rows"]),
        scoring_summary=dict(scoring["summary"]),
        blind_log_status=str(blind["status"]),
        blind_log_error=blind["error"],
        blind_log_tail=tuple(blind["rows"]),
        pm_market_questions=dict(blind.get("questions") or {}),
        venues_runner_status=runner_status,
        venues_runner_error=runner_error,
        venues_runner_state=dict(runner_state),
        runner_cycles=int(runner_cycles),
        hourly_ticks=int(hourly_ticks),
        fill_integrity=fill_integrity,
        arb_telemetry=dict(arb_telemetry),
        venue_errors=dict(venue_errors),
        last_cycle_venue_errors=dict(last_cycle_venue_errors),
        last_venue_error_at=dict(last_venue_error_at),
        pending_maker_orders=dict(pending_orders),
        open_carry_by_coin=dict(open_carry),
        maker_fills_checked=int(maker_checked),
        maker_fills_trade_through=int(maker_through),
        hl_cycles=int(hl_cycles),
        pm_cycles=int(pm_cycles),
        kalshi_cycles=int(kalshi_cycles),
        hl_errors=int(hl_errors),
        pm_errors=int(pm_errors),
        kalshi_errors=int(kalshi_errors),
        risk_state_status=str(risk_final_status),
        risk_state_error=risk_final_error,
        risk_state=dict(risk_state),
        risk_state_name=risk_name,
        high_watermark_equity=high_watermark,
        equity_anchor=equity_anchor,
        breaker=breaker,
        portfolio_status=str(portfolio_final_status),
        portfolio_error=portfolio_final_error,
        portfolio_state=dict(portfolio_state),
        portfolio_positions=tuple(portfolio_positions),
        portfolio_cash=portfolio_cash,
        portfolio_equity=portfolio_equity,
        equity_curve_status=str(curve["status"]),
        equity_curve_error=curve["error"],
        equity_curve=tuple(curve["rows"]),
        replays_status=str(replays_payload["status"]),
        replays_error=replays_payload["error"],
        replays=dict(replays_payload["replays"]),
        replay_files=tuple(replays_payload["files"]),
        live_arms=tuple(live_arms),
        systemd_statuses=dict(systemd),
        check_systemd=bool(check_systemd),
        market_data_status=str(market_data["status"]),
        market_data_source=market_data["source"],
        market_data_age_seconds=market_data["age_seconds"],
        market_data_fresh=bool(market_data["fresh"]),
        market_data_fresh_count=int(market_data["fresh_count"]),
        market_data_symbol_count=int(market_data["symbol_count"]),
        news_pipeline_status=str(news_pipeline["status"]),
        news_pipeline_healthy=bool(news_pipeline["healthy"]),
        news_pipeline_fresh=bool(news_pipeline["fresh"]),
        news_pipeline_age_seconds=news_pipeline["age_seconds"],
        news_pipeline_updated_at=news_pipeline["updated_at"],
        news_pipeline_latest_headline_ts=news_pipeline["latest_headline_ts"],
        news_pipeline_total_headlines=int(news_pipeline["total_headlines_stored"]),
        news_pipeline_new_headlines=int(news_pipeline["new_headlines_this_run"]),
        news_pipeline_counts=dict(news_pipeline["counts"]),
        news_pipeline_errors=tuple(news_pipeline["errors"]),
        news_pipeline_recent_headlines=tuple(news_pipeline["recent_headlines"]),
        news_pipeline_pm_ai_cached=int(news_pipeline["pm_ai_cached"]),
        news_jsonl_bytes=int(news_pipeline["news_jsonl_bytes"]),
        live_headlines_bytes=int(news_pipeline["live_headlines_bytes"]),
        intel_store_status=str(news_pipeline["intel_store_status"]),
        intel_store_events_count=int(news_pipeline["intel_store_events_count"]),
        intel_store_rejected_count=int(news_pipeline["intel_store_rejected_count"]),
        operational_alerts=operational_alerts,
    )
