"""Pre-registered forward-paper evaluator for Lean Wave 6 (SPEC-W6-04).

The module is deliberately pure and read-only.  It does not talk to a broker or
a venue, does not place orders, and never invents a fill, a price, or a PnL.
Live evidence is read through :meth:`src.accounting.AccountingLedger.open_readonly`
and every report is pinned to a pre-registration hash so thresholds cannot be
moved after the fact.

The pre-registered window and thresholds are data, not defaults that a caller
may silently relax: :func:`evaluate_forward_paper` copies the registration into
the report and :func:`verify_forward_report_hash` protects the rendered file.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping

from src.accounting import AccountingLedger

__all__ = [
    "FORWARD_PAPER_VERSION",
    "DEFAULT_MIN_ADDITIONAL_FILLS",
    "DEFAULT_MAX_DRAWDOWN_BUDGET_PCT",
    "DEFAULT_KILL_EXPECTANCY_THRESHOLD_BPS",
    "INITIAL_W6_BASELINE_COMMIT",
    "INITIAL_W6_PREREG_AT",
    "INITIAL_W6_WINDOW_START",
    "INITIAL_W6_WINDOW_END",
    "ForwardPaperPreRegistration",
    "ForwardPaperInput",
    "ForwardPaperReport",
    "create_preregistration",
    "verify_preregistration_hash",
    "verify_forward_report_hash",
    "evaluate_forward_paper",
    "load_forward_paper_input_from_ledger",
    "load_forward_paper_report",
    "forward_paper_report_from_dict",
    "render_forward_paper_markdown",
    "build_initial_w6_forward_paper_report",
]

FORWARD_PAPER_VERSION = "1.0.0"
DEFAULT_MIN_ADDITIONAL_FILLS = 100
DEFAULT_MAX_DRAWDOWN_BUDGET_PCT = 0.08
DEFAULT_KILL_EXPECTANCY_THRESHOLD_BPS = 0.0

# Pinned so the committed Wave 6 artifacts stay byte-identically recomputable
# after later commits: moving these anchors would change the pre-registration.
INITIAL_W6_BASELINE_COMMIT = "f2e01a3"
INITIAL_W6_PREREG_AT = "2026-12-06T09:47:54+00:00"
INITIAL_W6_WINDOW_START = "2026-12-07T00:00:00+00:00"
INITIAL_W6_WINDOW_END = "2027-02-01T00:00:00+00:00"

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ACCOUNTING_ONLY_GAPS = frozenset({"no_fills", "insufficient_fills"})


def _canonical_json(payload: Any) -> str:
    """Canonical JSON used by every hash in this module (sorted, compact)."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value.strip()))


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.fullmatch(value.strip()))


def _finite(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite number.")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite number.") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite, got {value!r}.")
    return number


def _utc_timestamp(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty ISO-8601 string.")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} is not valid ISO-8601: {value!r}.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{field_name} must be an explicit UTC timestamp: {value!r}.")
    return text


def _date_key(value: Any) -> str:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise ValueError(f"daily_trade_bps dates must be YYYY-MM-DD, got {value!r}.")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"daily_trade_bps date is not a real date: {value!r}.") from exc
    return value


def _percentile(values: Iterable[float], quantile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("cannot take a percentile of an empty sequence.")
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _pre_registration_payload(
    *,
    window_start: str,
    window_end: str,
    min_additional_fills: int,
    max_drawdown_budget_pct: float,
    kill_expectancy_threshold_bps: float,
    pre_registered_at: str,
    git_commit: str,
) -> dict[str, Any]:
    return {
        "window_start": window_start,
        "window_end": window_end,
        "min_additional_fills": min_additional_fills,
        "max_drawdown_budget_pct": max_drawdown_budget_pct,
        "kill_expectancy_threshold_bps": kill_expectancy_threshold_bps,
        "pre_registered_at": pre_registered_at,
        "git_commit": git_commit,
    }


def _validate_pre_registration_values(
    *,
    window_start: Any,
    window_end: Any,
    min_additional_fills: Any,
    max_drawdown_budget_pct: Any,
    kill_expectancy_threshold_bps: Any,
    pre_registered_at: Any,
    git_commit: Any,
) -> tuple[str, str, int, float, float, str, str]:
    start = _utc_timestamp(window_start, "window_start")
    end = _utc_timestamp(window_end, "window_end")
    start_parsed = datetime.fromisoformat(start.replace("Z", "+00:00"))
    end_parsed = datetime.fromisoformat(end.replace("Z", "+00:00"))
    if start_parsed >= end_parsed:
        raise ValueError("window_end must be strictly after window_start.")

    if isinstance(min_additional_fills, bool) or not isinstance(
        min_additional_fills, int
    ):
        raise ValueError("min_additional_fills must be an integer.")
    if min_additional_fills < 1:
        raise ValueError("min_additional_fills must be >= 1.")

    drawdown = _finite(max_drawdown_budget_pct, "max_drawdown_budget_pct")
    if not (0.0 < drawdown <= 1.0):
        raise ValueError("max_drawdown_budget_pct must be in (0.0, 1.0].")

    kill_threshold = _finite(
        kill_expectancy_threshold_bps, "kill_expectancy_threshold_bps"
    )
    registered = _utc_timestamp(pre_registered_at, "pre_registered_at")
    commit = git_commit.strip() if isinstance(git_commit, str) else ""
    if not _is_sha(commit):
        raise ValueError("git_commit must be a 7-64 character hexadecimal SHA.")
    return (
        start,
        end,
        int(min_additional_fills),
        drawdown,
        kill_threshold,
        registered,
        commit,
    )


@dataclass(frozen=True)
class ForwardPaperPreRegistration:
    """Frozen thresholds registered before any forward-paper fill was counted."""

    window_start: str
    window_end: str
    min_additional_fills: int = DEFAULT_MIN_ADDITIONAL_FILLS
    max_drawdown_budget_pct: float = DEFAULT_MAX_DRAWDOWN_BUDGET_PCT
    kill_expectancy_threshold_bps: float = DEFAULT_KILL_EXPECTANCY_THRESHOLD_BPS
    pre_registered_at: str = ""
    git_commit: str = ""
    pre_reg_sha256: str = ""

    def __post_init__(self) -> None:
        values = _validate_pre_registration_values(
            window_start=self.window_start,
            window_end=self.window_end,
            min_additional_fills=self.min_additional_fills,
            max_drawdown_budget_pct=self.max_drawdown_budget_pct,
            kill_expectancy_threshold_bps=self.kill_expectancy_threshold_bps,
            pre_registered_at=self.pre_registered_at,
            git_commit=self.git_commit,
        )
        start, end, minimum, drawdown, kill_threshold, registered, commit = values
        payload = _pre_registration_payload(
            window_start=start,
            window_end=end,
            min_additional_fills=minimum,
            max_drawdown_budget_pct=drawdown,
            kill_expectancy_threshold_bps=kill_threshold,
            pre_registered_at=registered,
            git_commit=commit,
        )
        digest = str(self.pre_reg_sha256 or "").strip()
        if digest and not _is_sha256(digest):
            raise ValueError("pre_reg_sha256 must be a 64-character hexadecimal SHA-256.")
        if not digest:
            digest = _sha256(payload)
        object.__setattr__(self, "window_start", start)
        object.__setattr__(self, "window_end", end)
        object.__setattr__(self, "min_additional_fills", minimum)
        object.__setattr__(self, "max_drawdown_budget_pct", drawdown)
        object.__setattr__(self, "kill_expectancy_threshold_bps", kill_threshold)
        object.__setattr__(self, "pre_registered_at", registered)
        object.__setattr__(self, "git_commit", commit)
        object.__setattr__(self, "pre_reg_sha256", digest.lower())

    def to_dict(self) -> dict[str, Any]:
        payload = _pre_registration_payload(
            window_start=self.window_start,
            window_end=self.window_end,
            min_additional_fills=self.min_additional_fills,
            max_drawdown_budget_pct=self.max_drawdown_budget_pct,
            kill_expectancy_threshold_bps=self.kill_expectancy_threshold_bps,
            pre_registered_at=self.pre_registered_at,
            git_commit=self.git_commit,
        )
        payload["pre_reg_sha256"] = self.pre_reg_sha256
        return payload


def create_preregistration(
    *,
    window_start: str,
    window_end: str,
    pre_registered_at: str,
    git_commit: str,
    min_additional_fills: int = DEFAULT_MIN_ADDITIONAL_FILLS,
    max_drawdown_budget_pct: float = DEFAULT_MAX_DRAWDOWN_BUDGET_PCT,
    kill_expectancy_threshold_bps: float = DEFAULT_KILL_EXPECTANCY_THRESHOLD_BPS,
) -> ForwardPaperPreRegistration:
    """Build a valid, self-hashed pre-registration (no defaults hidden from view)."""
    start, end, minimum, drawdown, kill_threshold, registered, commit = (
        _validate_pre_registration_values(
            window_start=window_start,
            window_end=window_end,
            min_additional_fills=min_additional_fills,
            max_drawdown_budget_pct=max_drawdown_budget_pct,
            kill_expectancy_threshold_bps=kill_expectancy_threshold_bps,
            pre_registered_at=pre_registered_at,
            git_commit=git_commit,
        )
    )
    payload = _pre_registration_payload(
        window_start=start,
        window_end=end,
        min_additional_fills=minimum,
        max_drawdown_budget_pct=drawdown,
        kill_expectancy_threshold_bps=kill_threshold,
        pre_registered_at=registered,
        git_commit=commit,
    )
    return ForwardPaperPreRegistration(
        window_start=start,
        window_end=end,
        min_additional_fills=minimum,
        max_drawdown_budget_pct=drawdown,
        kill_expectancy_threshold_bps=kill_threshold,
        pre_registered_at=registered,
        git_commit=commit,
        pre_reg_sha256=_sha256(payload),
    )


def verify_preregistration_hash(preregistration: ForwardPaperPreRegistration) -> bool:
    """Recompute the registration hash; a malformed object fails closed."""
    if not isinstance(preregistration, ForwardPaperPreRegistration):
        return False
    if not _is_sha256(preregistration.pre_reg_sha256):
        return False
    payload = _pre_registration_payload(
        window_start=preregistration.window_start,
        window_end=preregistration.window_end,
        min_additional_fills=preregistration.min_additional_fills,
        max_drawdown_budget_pct=preregistration.max_drawdown_budget_pct,
        kill_expectancy_threshold_bps=preregistration.kill_expectancy_threshold_bps,
        pre_registered_at=preregistration.pre_registered_at,
        git_commit=preregistration.git_commit,
    )
    return preregistration.pre_reg_sha256.lower() == _sha256(payload)


@dataclass(frozen=True)
class ForwardPaperInput:
    """Typed evidence input; the live loader fills it from the read-only ledger."""

    fill_count: int
    equities_alpha_pnl_usd: float
    sgov_carry_pnl_usd: float
    polymarket_paper_pnl_usd: float = 0.0
    hyperliquid_paper_pnl_usd: float = 0.0
    daily_trade_bps: tuple[tuple[str, float], ...] = ()
    max_drawdown_pct: float = 0.0
    unreconciled_count: int = 0
    reconciliation_gaps: tuple[str, ...] = ()
    source: str = "accounting_ledger_readonly"

    def __post_init__(self) -> None:
        if isinstance(self.fill_count, bool) or not isinstance(self.fill_count, int):
            raise ValueError("fill_count must be an integer.")
        if self.fill_count < 0:
            raise ValueError("fill_count must be >= 0.")
        if isinstance(self.unreconciled_count, bool) or not isinstance(
            self.unreconciled_count, int
        ):
            raise ValueError("unreconciled_count must be an integer.")
        if self.unreconciled_count < 0:
            raise ValueError("unreconciled_count must be >= 0.")

        values = {
            "equities_alpha_pnl_usd": self.equities_alpha_pnl_usd,
            "sgov_carry_pnl_usd": self.sgov_carry_pnl_usd,
            "polymarket_paper_pnl_usd": self.polymarket_paper_pnl_usd,
            "hyperliquid_paper_pnl_usd": self.hyperliquid_paper_pnl_usd,
            "max_drawdown_pct": self.max_drawdown_pct,
        }
        checked = {name: _finite(value, name) for name, value in values.items()}
        if checked["max_drawdown_pct"] < 0.0:
            raise ValueError("max_drawdown_pct must be >= 0.")

        raw_bps = self.daily_trade_bps
        if raw_bps is None:
            raw_bps = ()
        if not isinstance(raw_bps, (list, tuple)):
            raise ValueError("daily_trade_bps must be a sequence of (date, bps) pairs.")
        pairs: list[tuple[str, float]] = []
        for item in raw_bps:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError(
                    "daily_trade_bps entries must be (YYYY-MM-DD, bps) pairs."
                )
            pairs.append((_date_key(item[0]), _finite(item[1], "daily_trade_bps bps")))

        raw_gaps = self.reconciliation_gaps
        if raw_gaps is None:
            raw_gaps = ()
        if isinstance(raw_gaps, str) or not isinstance(raw_gaps, (list, tuple)):
            raise ValueError("reconciliation_gaps must be a sequence of strings.")
        gaps = tuple(str(gap) for gap in raw_gaps)
        if any(not gap for gap in gaps):
            raise ValueError("reconciliation_gaps entries must be non-empty strings.")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be a non-empty string.")

        object.__setattr__(self, "equities_alpha_pnl_usd", checked["equities_alpha_pnl_usd"])
        object.__setattr__(self, "sgov_carry_pnl_usd", checked["sgov_carry_pnl_usd"])
        object.__setattr__(
            self, "polymarket_paper_pnl_usd", checked["polymarket_paper_pnl_usd"]
        )
        object.__setattr__(
            self, "hyperliquid_paper_pnl_usd", checked["hyperliquid_paper_pnl_usd"]
        )
        object.__setattr__(self, "max_drawdown_pct", checked["max_drawdown_pct"])
        object.__setattr__(self, "daily_trade_bps", tuple(pairs))
        object.__setattr__(self, "reconciliation_gaps", gaps)
        object.__setattr__(self, "source", self.source.strip())


def load_forward_paper_input_from_ledger(
    ledger_path: str | Path,
    *,
    polymarket_paper_pnl_usd: float = 0.0,
    hyperliquid_paper_pnl_usd: float = 0.0,
    daily_trade_bps: Iterable[tuple[str, float]] = (),
    max_drawdown_pct: float = 0.0,
    min_trades: int = 0,
    now: datetime | None = None,
) -> ForwardPaperInput:
    """Read fill truth through a strictly read-only ledger handle.

    ``trading_evidence`` adds ``no_fills`` / ``insufficient_fills`` when the
    sample is empty or below a caller-requested minimum.  Those two are sample
    size facts, not integrity failures, so they are filtered here.  Every real
    integrity gap (``future_dated_fill``, ``unreconciled_activity:*``, ...) is
    preserved verbatim and blocks reconciliation.
    """
    with AccountingLedger.open_readonly(ledger_path) as ledger:
        evidence = ledger.trading_evidence(min_trades=min_trades, now=now)
    gaps = tuple(
        gap for gap in evidence.reconciliation_gaps if gap not in _ACCOUNTING_ONLY_GAPS
    )
    return ForwardPaperInput(
        fill_count=evidence.fill_count,
        equities_alpha_pnl_usd=float(evidence.trading_pnl),
        sgov_carry_pnl_usd=float(evidence.carry_pnl),
        polymarket_paper_pnl_usd=polymarket_paper_pnl_usd,
        hyperliquid_paper_pnl_usd=hyperliquid_paper_pnl_usd,
        daily_trade_bps=tuple(daily_trade_bps or ()),
        max_drawdown_pct=max_drawdown_pct,
        unreconciled_count=evidence.unreconciled_count,
        reconciliation_gaps=gaps,
        source="accounting_ledger_readonly",
    )


def _mean(values: Iterable[float]) -> float:
    materialized = list(values)
    return sum(materialized) / len(materialized)


def _day_blocked_bootstrap_ci(
    daily_trade_bps: tuple[tuple[str, float], ...],
    *,
    bootstrap_resamples: int,
    block_days: int,
    seed: int,
) -> tuple[float, float]:
    """Deterministic circular block bootstrap over trading days.

    Entries may be per-day aggregates or individual trades.  Grouping by date
    first makes the resampling unit the trading day, so intraday correlation is
    not treated as independent evidence.
    """
    by_day: dict[str, list[float]] = {}
    for day, bps in daily_trade_bps:
        by_day.setdefault(day, []).append(bps)
    days = sorted(by_day)
    if not days:
        raise ValueError("daily_trade_bps must not be empty when computing a CI.")
    if isinstance(bootstrap_resamples, bool) or not isinstance(bootstrap_resamples, int):
        raise ValueError("bootstrap_resamples must be an integer.")
    if bootstrap_resamples < 1:
        raise ValueError("bootstrap_resamples must be >= 1.")
    if isinstance(block_days, bool) or not isinstance(block_days, int):
        raise ValueError("block_days must be an integer.")
    if block_days < 1:
        raise ValueError("block_days must be >= 1.")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer.")

    rng = random.Random(seed)
    day_count = len(days)
    block = min(block_days, day_count)
    draws: list[float] = []
    for _ in range(bootstrap_resamples):
        sampled: list[str] = []
        start = rng.randrange(day_count)
        while len(sampled) < day_count:
            take = min(block, day_count - len(sampled))
            for offset in range(take):
                sampled.append(days[(start + offset) % day_count])
            start = rng.randrange(day_count)
        values = [bps for day in sampled for bps in by_day[day]]
        draws.append(_mean(values))
    return _percentile(draws, 0.025), _percentile(draws, 0.975)


def _report_payload(report: ForwardPaperReport) -> dict[str, Any]:
    return {
        "preregistration": report.preregistration.to_dict(),
        "fill_count": report.fill_count,
        "fill_gate_passed": report.fill_gate_passed,
        "equities_alpha_pnl_usd": report.equities_alpha_pnl_usd,
        "sgov_carry_pnl_usd": report.sgov_carry_pnl_usd,
        "polymarket_paper_pnl_usd": report.polymarket_paper_pnl_usd,
        "hyperliquid_paper_pnl_usd": report.hyperliquid_paper_pnl_usd,
        "total_equities_and_carry_pnl_usd": report.total_equities_and_carry_pnl_usd,
        "net_expectancy_bps": report.net_expectancy_bps,
        "ci_95_low_bps": report.ci_95_low_bps,
        "ci_95_high_bps": report.ci_95_high_bps,
        "max_drawdown_pct": report.max_drawdown_pct,
        "drawdown_gate_passed": report.drawdown_gate_passed,
        "unreconciled_count": report.unreconciled_count,
        "reconciliation_gaps": list(report.reconciliation_gaps),
        "reconciled": report.reconciled,
        "source": report.source,
        "bootstrap_resamples": report.bootstrap_resamples,
        "block_days": report.block_days,
        "seed": report.seed,
    }


@dataclass(frozen=True)
class ForwardPaperReport:
    """Immutable, hash-protected forward-paper evaluation."""

    preregistration: ForwardPaperPreRegistration
    fill_count: int
    fill_gate_passed: bool
    equities_alpha_pnl_usd: float
    sgov_carry_pnl_usd: float
    polymarket_paper_pnl_usd: float
    hyperliquid_paper_pnl_usd: float
    total_equities_and_carry_pnl_usd: float
    net_expectancy_bps: float | None
    ci_95_low_bps: float | None
    ci_95_high_bps: float | None
    max_drawdown_pct: float
    drawdown_gate_passed: bool
    unreconciled_count: int
    reconciliation_gaps: tuple[str, ...]
    reconciled: bool
    source: str = "accounting_ledger_readonly"
    bootstrap_resamples: int = 1000
    block_days: int = 5
    seed: int = 42
    report_sha256: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.preregistration, ForwardPaperPreRegistration):
            raise ValueError("preregistration must be a ForwardPaperPreRegistration.")
        if isinstance(self.fill_count, bool) or not isinstance(self.fill_count, int):
            raise ValueError("fill_count must be an integer.")
        if self.fill_count < 0:
            raise ValueError("fill_count must be >= 0.")
        if not isinstance(self.fill_gate_passed, bool):
            raise ValueError("fill_gate_passed must be a boolean.")
        for name in (
            "equities_alpha_pnl_usd",
            "sgov_carry_pnl_usd",
            "polymarket_paper_pnl_usd",
            "hyperliquid_paper_pnl_usd",
            "total_equities_and_carry_pnl_usd",
            "max_drawdown_pct",
        ):
            object.__setattr__(
                self, name, _finite(getattr(self, name), name)
            )
        if self.max_drawdown_pct < 0.0:
            raise ValueError("max_drawdown_pct must be >= 0.")
        for name in ("net_expectancy_bps", "ci_95_low_bps", "ci_95_high_bps"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _finite(value, name))
        if isinstance(self.unreconciled_count, bool) or not isinstance(
            self.unreconciled_count, int
        ):
            raise ValueError("unreconciled_count must be an integer.")
        if self.unreconciled_count < 0:
            raise ValueError("unreconciled_count must be >= 0.")
        raw_gaps = self.reconciliation_gaps
        if isinstance(raw_gaps, str) or (
            raw_gaps is not None and not isinstance(raw_gaps, (list, tuple))
        ):
            raise ValueError("reconciliation_gaps must be a sequence of strings.")
        object.__setattr__(
            self,
            "reconciliation_gaps",
            tuple(str(gap) for gap in raw_gaps or ()),
        )
        if not isinstance(self.reconciled, bool):
            raise ValueError("reconciled must be a boolean.")
        if not isinstance(self.drawdown_gate_passed, bool):
            raise ValueError("drawdown_gate_passed must be a boolean.")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be a non-empty string.")
        for name in ("bootstrap_resamples", "block_days", "seed"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{name} must be an integer.")
        if self.bootstrap_resamples < 1:
            raise ValueError("bootstrap_resamples must be >= 1.")
        if self.block_days < 1:
            raise ValueError("block_days must be >= 1.")
        digest = str(self.report_sha256 or "").strip()
        if digest and not _is_sha256(digest):
            raise ValueError("report_sha256 must be a 64-character hexadecimal SHA-256.")
        if not digest:
            digest = _sha256(_report_payload(self))
        object.__setattr__(self, "report_sha256", digest.lower())

    @property
    def fill_progress(self) -> str:
        return f"{self.fill_count} / {self.preregistration.min_additional_fills}"

    def to_dict(self) -> dict[str, Any]:
        payload = _report_payload(self)
        payload["report_sha256"] = self.report_sha256
        return payload


def verify_forward_report_hash(report: ForwardPaperReport) -> bool:
    """Recompute the report hash; malformed or tampered reports fail closed."""
    if not isinstance(report, ForwardPaperReport):
        return False
    if not _is_sha256(report.report_sha256):
        return False
    try:
        payload = _report_payload(report)
    except (KeyError, TypeError, ValueError):
        return False
    return report.report_sha256.lower() == _sha256(payload)


def evaluate_forward_paper(
    preregistration: ForwardPaperPreRegistration,
    paper_input: ForwardPaperInput,
    *,
    bootstrap_resamples: int = 1000,
    block_days: int = 5,
    seed: int = 42,
) -> ForwardPaperReport:
    """Evaluate typed evidence against frozen thresholds; never mutates inputs."""
    if not isinstance(preregistration, ForwardPaperPreRegistration):
        raise ValueError("preregistration must be a ForwardPaperPreRegistration.")
    if not verify_preregistration_hash(preregistration):
        raise ValueError("pre-registration hash verification failed.")
    if not isinstance(paper_input, ForwardPaperInput):
        raise ValueError("paper_input must be a ForwardPaperInput.")
    if isinstance(bootstrap_resamples, bool) or not isinstance(bootstrap_resamples, int):
        raise ValueError("bootstrap_resamples must be an integer.")
    if bootstrap_resamples < 1:
        raise ValueError("bootstrap_resamples must be >= 1.")
    if isinstance(block_days, bool) or not isinstance(block_days, int):
        raise ValueError("block_days must be an integer.")
    if block_days < 1:
        raise ValueError("block_days must be >= 1.")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer.")

    daily = paper_input.daily_trade_bps
    if daily:
        net_expectancy: float | None = _mean(bps for _day, bps in daily)
        ci_low, ci_high = _day_blocked_bootstrap_ci(
            daily,
            bootstrap_resamples=bootstrap_resamples,
            block_days=block_days,
            seed=seed,
        )
    else:
        net_expectancy = None
        ci_low = None
        ci_high = None

    total = paper_input.equities_alpha_pnl_usd + paper_input.sgov_carry_pnl_usd
    reconciled = (
        paper_input.unreconciled_count == 0
        and len(paper_input.reconciliation_gaps) == 0
    )
    fill_gate_passed = (
        paper_input.fill_count >= preregistration.min_additional_fills
    )
    drawdown_gate_passed = (
        paper_input.max_drawdown_pct <= preregistration.max_drawdown_budget_pct
    )
    return ForwardPaperReport(
        preregistration=preregistration,
        fill_count=paper_input.fill_count,
        fill_gate_passed=fill_gate_passed,
        equities_alpha_pnl_usd=paper_input.equities_alpha_pnl_usd,
        sgov_carry_pnl_usd=paper_input.sgov_carry_pnl_usd,
        polymarket_paper_pnl_usd=paper_input.polymarket_paper_pnl_usd,
        hyperliquid_paper_pnl_usd=paper_input.hyperliquid_paper_pnl_usd,
        total_equities_and_carry_pnl_usd=total,
        net_expectancy_bps=net_expectancy,
        ci_95_low_bps=ci_low,
        ci_95_high_bps=ci_high,
        max_drawdown_pct=paper_input.max_drawdown_pct,
        drawdown_gate_passed=drawdown_gate_passed,
        unreconciled_count=paper_input.unreconciled_count,
        reconciliation_gaps=paper_input.reconciliation_gaps,
        reconciled=reconciled,
        source=paper_input.source,
        bootstrap_resamples=bootstrap_resamples,
        block_days=block_days,
        seed=seed,
    )


def forward_paper_report_from_dict(document: Mapping[str, Any]) -> ForwardPaperReport:
    """Rebuild a report from its JSON representation (hash is re-verified later)."""
    if not isinstance(document, Mapping):
        raise ValueError("forward paper report root must be an object.")
    allowed = {item.name for item in fields(ForwardPaperReport)}
    unknown = set(document) - allowed
    if unknown:
        raise ValueError(f"unknown forward report fields: {sorted(unknown)}")
    prereg_document = document.get("preregistration")
    if not isinstance(prereg_document, Mapping):
        raise ValueError("forward report is missing the preregistration object.")
    prereg_allowed = {item.name for item in fields(ForwardPaperPreRegistration)}
    prereg_unknown = set(prereg_document) - prereg_allowed
    if prereg_unknown:
        raise ValueError(
            f"unknown pre-registration fields: {sorted(prereg_unknown)}"
        )
    prereg = ForwardPaperPreRegistration(**dict(prereg_document))
    payload = dict(document)
    payload["preregistration"] = prereg
    return ForwardPaperReport(**payload)


def load_forward_paper_report(path: str | Path) -> ForwardPaperReport:
    """Read a forward-paper JSON report; read-only and fail-closed."""
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, Mapping):
        raise ValueError("forward paper report root must be a JSON object.")
    if not _is_sha256(document.get("report_sha256")):
        raise ValueError("forward paper report is missing a 64-hex report_sha256.")
    return forward_paper_report_from_dict(document)


def _format_usd(value: float) -> str:
    number = 0.0 if value == 0.0 else value
    if number < 0.0:
        return f"-${abs(number):,.2f}"
    return f"${number:,.2f}"


def _format_optional_bps(value: float | None, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f} bps"


def _format_gaps(gaps: Iterable[str]) -> str:
    materialized = list(gaps)
    return ", ".join(f"`{gap}`" for gap in materialized) if materialized else "none"


def render_forward_paper_markdown(report: ForwardPaperReport) -> str:
    """Deterministic Markdown (no clock, no locale) for the committed artifact."""
    if not isinstance(report, ForwardPaperReport):
        raise ValueError("report must be a ForwardPaperReport.")
    prereg = report.preregistration
    lines = [
        "# Wave 6 — Pre-Registered Forward-Paper Report",
        "",
        f"Evaluator version: `{FORWARD_PAPER_VERSION}`",
        f"Evidence source: `{report.source}`",
        "",
        "## Pre-registration (verbatim)",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| window_start | `{prereg.window_start}` |",
        f"| window_end | `{prereg.window_end}` |",
        f"| min_additional_fills | `{prereg.min_additional_fills}` |",
        f"| max_drawdown_budget_pct | `{prereg.max_drawdown_budget_pct}` |",
        f"| kill_expectancy_threshold_bps | `{prereg.kill_expectancy_threshold_bps}` |",
        f"| pre_registered_at | `{prereg.pre_registered_at}` |",
        f"| git_commit | `{prereg.git_commit}` |",
        f"| pre_reg_sha256 | `{prereg.pre_reg_sha256}` |",
        "",
        "## Fill progress",
        "",
        f"Forward fills: **{report.fill_progress}**",
        "",
        f"Fill gate passed: `{str(report.fill_gate_passed).lower()}`",
        (
            "Status: **STAY_SOAK** — the pre-registered fill gate is not met."
            if not report.fill_gate_passed
            else "Status: fill gate met; a separate go/no-go decision is required."
        ),
        "",
        "## PnL separation",
        "",
        "| Track | PnL (USD) |",
        "| --- | ---: |",
        f"| Equities Alpha | {_format_usd(report.equities_alpha_pnl_usd)} |",
        f"| SGOV Carry | {_format_usd(report.sgov_carry_pnl_usd)} |",
        f"| Total Equities + Carry | {_format_usd(report.total_equities_and_carry_pnl_usd)} |",
        f"| Polymarket Paper | {_format_usd(report.polymarket_paper_pnl_usd)} |",
        f"| Hyperliquid Paper | {_format_usd(report.hyperliquid_paper_pnl_usd)} |",
        "",
        ("SGOV carry is reported on its own line and is never counted as "
         "equities alpha."),
        "",
        "## Reconciliation",
        "",
        f"Reconciled: `{str(report.reconciled).lower()}`",
        f"Unreconciled activities: `{report.unreconciled_count}`",
        f"Integrity gaps: {_format_gaps(report.reconciliation_gaps)}",
        "",
        "## Day-blocked bootstrap 95% CI",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| net_expectancy_bps | {_format_optional_bps(report.net_expectancy_bps)} |",
        f"| ci_95_low_bps | {_format_optional_bps(report.ci_95_low_bps)} |",
        f"| ci_95_high_bps | {_format_optional_bps(report.ci_95_high_bps)} |",
        f"| bootstrap_resamples | `{report.bootstrap_resamples}` |",
        f"| block_days | `{report.block_days}` |",
        f"| seed | `{report.seed}` |",
        "",
        "## Drawdown budget",
        "",
        f"Observed max drawdown: `{report.max_drawdown_pct}`",
        f"Pre-registered budget: `{prereg.max_drawdown_budget_pct}`",
        f"Drawdown gate passed: `{str(report.drawdown_gate_passed).lower()}`",
        "",
        "## Report hash",
        "",
        "```text",
        report.report_sha256,
        "```",
        "",
        "## What remains unproven",
        "",
        (
            f"- Only {report.fill_progress} live forward fills are recorded; the "
            f"pre-registered minimum is {prereg.min_additional_fills}."
        ),
        (
            "- No profitability, positive expectancy, or statistically "
            "significant edge is claimed by this report."
        ),
        (
            "- Polymarket and Hyperliquid results are paper-only and are not "
            "evidence of real-capital performance."
        ),
        (
            "- The pre-registered forward window is not complete; the strategy "
            "remains in soak until the fill gate and decision gate both pass."
        ),
        "",
    ]
    return "\n".join(lines)


def build_initial_w6_forward_paper_report() -> ForwardPaperReport:
    """Honest initial report: 0 / 100 live forward fills, $0.00 everywhere."""
    preregistration = create_preregistration(
        window_start=INITIAL_W6_WINDOW_START,
        window_end=INITIAL_W6_WINDOW_END,
        pre_registered_at=INITIAL_W6_PREREG_AT,
        git_commit=INITIAL_W6_BASELINE_COMMIT,
    )
    paper_input = ForwardPaperInput(
        fill_count=0,
        equities_alpha_pnl_usd=0.0,
        sgov_carry_pnl_usd=0.0,
        polymarket_paper_pnl_usd=0.0,
        hyperliquid_paper_pnl_usd=0.0,
        daily_trade_bps=(),
        max_drawdown_pct=0.0,
        unreconciled_count=0,
        reconciliation_gaps=(),
        source="accounting_ledger_readonly",
    )
    return evaluate_forward_paper(preregistration, paper_input)
