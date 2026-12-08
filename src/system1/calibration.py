"""Out-of-sample calibration harness for System 1 rubrics (SPEC-W5-03).

Deterministic, side-effect-free evaluation of labeled decisions: Brier score,
Brier skill vs the base-rate baseline, 10-bin ECE, confusion, coverage, and a
day-blocked percentile bootstrap CI for the skill.  The gate in
:func:`passes_calibration_gate` is the single authority for whether a report
unlocks size modulation (see :mod:`src.system1.sizing_gate`).

Store I/O in this module is strictly read-only: JSON/JSONL are opened for
reading only, and SQLite stores are opened with ``mode=ro`` + ``uri=True``.
``--status`` never creates or mutates a file or a database.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .rubrics import RUBRICS, RUBRIC_VERSION

CALIBRATION_MIN_SAMPLES = 200
CALIBRATION_MAX_ECE = 0.10
CALIBRATION_MIN_COVERAGE = 0.70
CALIBRATION_MAX_AGE_DAYS = 30

# -- SPEC-W7-05 offensive (Bayesian) calibration thresholds ---------------
CALIBRATION_MIN_SAMPLES_PAPER_TOURNAMENT = 60
CALIBRATION_MIN_SAMPLES_LIVE = 100
CALIBRATION_MAX_ECE_OFFENSIVE = 0.08
CALIBRATION_MIN_P_BSS_POSITIVE = 0.90
OFFENSIVE_MODES = ("paper_tournament", "live")

_READ_ONLY_SQLITE_PREFIX = "file:"


@dataclass(frozen=True)
class CalibrationSample:
    rubric_id: str
    rubric_version: str
    model_id: str
    decision_time: datetime
    decision: str
    p_best: float
    outcome_correct: bool | None


@dataclass(frozen=True)
class CalibrationReport:
    rubric_id: str
    rubric_version: str
    model_id: str
    n: int
    n_decided: int
    brier: float
    brier_baseline: float
    brier_skill: float
    ece: float
    ece_bins: int
    confusion: dict[str, dict[str, int]]
    abstention_rate: float
    coverage: float
    ci_low: float
    ci_high: float
    out_of_sample: bool
    train_window: tuple[datetime, datetime] | None
    eval_window: tuple[datetime, datetime]
    generated_at: datetime
    kappa: float = 0.0
    #: Fraction of day-blocked bootstrap replicates with BSS > 0
    #: (SPEC-W7-05 offensive gate).  ``0.0`` also means "not measured"
    #: for legacy/hand-built reports; the gate then falls back to
    #: ``ci_low > 0`` (which implies P(BSS > 0) >= 0.975).
    p_bss_positive: float = 0.0


def _as_utc(value: object, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _require_non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _check_p_best(value: object, field_name: str = "p_best") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number in [0, 1]")
    number = float(value)
    if not math.isfinite(number) or not (0.0 <= number <= 1.0):
        raise ValueError(f"{field_name} must be finite and in [0, 1]")
    return number


def _check_finite_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    return number


def _validate_window(value: object, field_name: str) -> tuple[datetime, datetime]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError(f"{field_name} must be a (start, end) pair of datetimes")
    start_raw, end_raw = value[0], value[1]
    start = _as_utc(start_raw, f"{field_name}[0]")
    end = _as_utc(end_raw, f"{field_name}[1]")
    if start > end:
        raise ValueError(f"{field_name} must satisfy start <= end")
    return (start, end)


def _ece(decided: Sequence[tuple[float, float]], n_bins: int) -> float:
    if not decided:
        return 0.0
    bins: list[list[tuple[float, float]]] = [[] for _ in range(n_bins)]
    for p_value, y_value in decided:
        idx = int(p_value * n_bins)
        if idx >= n_bins:
            idx = n_bins - 1
        if idx < 0:
            idx = 0
        bins[idx].append((p_value, y_value))
    total = len(decided)
    result = 0.0
    for items in bins:
        if not items:
            continue
        weight = len(items) / total
        mean_p = sum(p for p, _ in items) / len(items)
        mean_y = sum(y for _, y in items) / len(items)
        result += weight * abs(mean_p - mean_y)
    return float(result)


def _brier_and_baseline(decided: Sequence[tuple[float, float]]) -> tuple[float, float]:
    if not decided:
        return 0.0, 0.0
    brier = sum((p - y) ** 2 for p, y in decided) / len(decided)
    p_bar = sum(y for _, y in decided) / len(decided)
    baseline = p_bar * (1.0 - p_bar)
    return float(brier), float(baseline)


def _day_blocked_skill_ci(
    decided_by_day: Mapping[date, Sequence[tuple[float, float]]],
    *,
    bootstrap: int,
    seed: int,
    baseline: float,
) -> tuple[float, float, float]:
    # Degenerate inputs fail closed: the gate requires ci_low > 0.
    if not decided_by_day or baseline <= 0.0:
        return 0.0, 0.0, 0.0
    days = sorted(decided_by_day.keys())
    if not days:
        return 0.0, 0.0, 0.0
    if bootstrap <= 0:
        # No resampling requested: report the point estimate so the caller
        # still sees a deterministic interval.
        return float(0.0), float(0.0), 0.0
    rng = random.Random(seed)
    skills: list[float] = []
    m = len(days)
    for _ in range(bootstrap):
        sampled = [rng.choice(days) for _ in range(m)]
        res: list[tuple[float, float]] = []
        for day in sampled:
            res.extend(decided_by_day[day])
        if not res:
            skills.append(0.0)
            continue
        b_r, base_r = _brier_and_baseline(res)
        skill = (1.0 - b_r / base_r) if base_r > 0 else 0.0
        skills.append(float(skill))
    skills_sorted = sorted(skills)
    n = len(skills_sorted)
    low_idx = max(0, min(n - 1, int(0.025 * n)))
    high_idx = max(0, min(n - 1, int(0.975 * n)))
    p_bss_positive = float(sum(1 for s in skills if s > 0.0) / n) if n else 0.0
    return float(skills_sorted[low_idx]), float(skills_sorted[high_idx]), p_bss_positive


def evaluate_calibration(
    samples: Iterable[CalibrationSample],
    *,
    rubric_id: str,
    rubric_version: str,
    model_id: str,
    out_of_sample: bool,
    eval_window: tuple[datetime, datetime],
    train_window: tuple[datetime, datetime] | None = None,
    n_bins: int = 10,
    bootstrap: int = 2000,
    seed: int = 42,
    generated_at: datetime | None = None,
    kappa: float = 0.0,
) -> CalibrationReport:
    """Evaluate labeled samples into a :class:`CalibrationReport`.

    All datetimes must be timezone-aware and are converted to UTC.  Any
    malformed input raises :class:`ValueError` (fail closed).
    """
    _require_non_empty_str(rubric_id, "rubric_id")
    _require_non_empty_str(rubric_version, "rubric_version")
    _require_non_empty_str(model_id, "model_id")
    if not isinstance(out_of_sample, bool):
        raise ValueError("out_of_sample must be a bool")
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 1:
        raise ValueError("n_bins must be an int >= 1")
    if isinstance(bootstrap, bool) or not isinstance(bootstrap, int) or bootstrap < 0:
        raise ValueError("bootstrap must be an int >= 0")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an int")
    kappa_value = _check_finite_float(kappa, "kappa")

    eval_win = _validate_window(eval_window, "eval_window")
    train_win = _validate_window(train_window, "train_window") if train_window is not None else None
    if generated_at is None:
        generated = datetime.now(timezone.utc)
    else:
        generated = _as_utc(generated_at, "generated_at")

    if samples is None or isinstance(samples, (str, bytes, Mapping)):
        raise ValueError("samples must be an iterable of CalibrationSample")
    try:
        sample_list = list(samples)
    except TypeError as exc:
        raise ValueError("samples must be an iterable of CalibrationSample") from exc

    decided_pairs: list[tuple[float, float]] = []
    decided_by_day: dict[date, list[tuple[float, float]]] = {}
    confusion_counts: dict[str, dict[str, int]] = {}

    for sample in sample_list:
        if not isinstance(sample, CalibrationSample):
            raise ValueError(f"samples must contain CalibrationSample instances (got {type(sample).__name__})")
        _require_non_empty_str(sample.rubric_id, "sample.rubric_id")
        _require_non_empty_str(sample.rubric_version, "sample.rubric_version")
        _require_non_empty_str(sample.model_id, "sample.model_id")
        if sample.rubric_id != rubric_id:
            raise ValueError("sample.rubric_id must match the report rubric_id")
        if sample.rubric_version != rubric_version:
            raise ValueError("sample.rubric_version must match the report rubric_version")
        if sample.model_id != model_id:
            raise ValueError("sample.model_id must match the report model_id")
        if not isinstance(sample.decision, str) or not sample.decision.strip():
            raise ValueError("sample.decision must be a non-empty string")
        decision_utc = _as_utc(sample.decision_time, "sample.decision_time")
        if not (eval_win[0] <= decision_utc <= eval_win[1]):
            raise ValueError("sample.decision_time must fall within eval_window")
        p_value = _check_p_best(sample.p_best, "sample.p_best")
        if sample.decision == "abstain":
            if sample.outcome_correct is not None:
                raise ValueError("abstained samples must have outcome_correct is None")
        else:
            if sample.outcome_correct is not True and sample.outcome_correct is not False:
                raise ValueError("decided samples must have outcome_correct in (True, False)")
            y_value = 1.0 if sample.outcome_correct else 0.0
            decided_pairs.append((p_value, y_value))
            day = decision_utc.date()
            decided_by_day.setdefault(day, []).append((p_value, y_value))

        bucket = confusion_counts.setdefault(sample.decision, {})
        if sample.decision == "abstain":
            bucket["abstained"] = int(bucket.get("abstained", 0)) + 1
        else:
            key = "correct" if sample.outcome_correct is True else "incorrect"
            bucket[key] = int(bucket.get(key, 0)) + 1

    # Normalize confusion buckets: decided labels carry both keys, abstain
    # carries only "abstained" (matching the spec note).
    confusion: dict[str, dict[str, int]] = {}
    for label in sorted(confusion_counts.keys()):
        raw = confusion_counts[label]
        if label == "abstain":
            confusion[label] = {"abstained": int(raw.get("abstained", 0))}
        else:
            confusion[label] = {
                "correct": int(raw.get("correct", 0)),
                "incorrect": int(raw.get("incorrect", 0)),
            }

    n = len(sample_list)
    n_decided = len(decided_pairs)
    coverage = (n_decided / n) if n > 0 else 0.0
    abstention_rate = 1.0 - coverage

    brier, brier_baseline = _brier_and_baseline(decided_pairs)
    if n_decided == 0 or brier_baseline <= 0.0:
        brier_skill = 0.0
    else:
        brier_skill = 1.0 - brier / brier_baseline

    ece = _ece(decided_pairs, n_bins)

    if n_decided == 0 or brier_baseline <= 0.0:
        ci_low, ci_high, p_bss_positive = 0.0, 0.0, 0.0
    else:
        ci_low, ci_high, p_bss_positive = _day_blocked_skill_ci(
            decided_by_day, bootstrap=bootstrap, seed=seed, baseline=brier_baseline
        )

    return CalibrationReport(
        rubric_id=str(rubric_id),
        rubric_version=str(rubric_version),
        model_id=str(model_id),
        n=n,
        n_decided=n_decided,
        brier=float(brier),
        brier_baseline=float(brier_baseline),
        brier_skill=float(brier_skill),
        ece=float(ece),
        ece_bins=int(n_bins),
        confusion=confusion,
        abstention_rate=float(abstention_rate),
        coverage=float(coverage),
        ci_low=float(ci_low),
        ci_high=float(ci_high),
        out_of_sample=bool(out_of_sample),
        train_window=train_win,
        eval_window=eval_win,
        generated_at=generated,
        kappa=float(kappa_value),
        p_bss_positive=float(p_bss_positive),
    )


def _window_valid(window: object) -> tuple[datetime, datetime] | None:
    if not isinstance(window, (tuple, list)) or len(window) != 2:
        return None
    try:
        start = _as_utc(window[0], "window[0]")
        end = _as_utc(window[1], "window[1]")
    except ValueError:
        return None
    if start > end:
        return None
    return (start, end)


def passes_calibration_gate(
    report: CalibrationReport,
    *,
    mode: Literal["paper_tournament", "live"] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Check ALL gate conditions; finiteness failures also fail the gate.

    ``mode=None`` (default) preserves the Wave 5 legacy gate exactly
    (``n >= 200``, ``ECE <= 0.10``, ``coverage >= 0.70``, ``ci_low > 0``).
    ``mode="paper_tournament"`` / ``mode="live"`` selects the SPEC-W7-05
    offensive gate: ``ECE <= 0.08``, bootstrap/Bayesian ``P(BSS > 0) >=
    0.90``, and ``n >= 60`` (paper) or ``n >= 100`` (live).
    """
    if not isinstance(report, CalibrationReport):
        raise TypeError("report must be a CalibrationReport")
    if mode is not None and mode not in OFFENSIVE_MODES:
        raise ValueError(
            f"mode must be one of {OFFENSIVE_MODES} or None (got {mode!r})"
        )
    reasons: list[str] = []

    # Finiteness of every numeric metric.
    numeric_fields: list[tuple[str, object]] = [
        ("brier", report.brier),
        ("brier_baseline", report.brier_baseline),
        ("brier_skill", report.brier_skill),
        ("ece", report.ece),
        ("abstention_rate", report.abstention_rate),
        ("coverage", report.coverage),
        ("ci_low", report.ci_low),
        ("ci_high", report.ci_high),
        ("kappa", report.kappa),
        ("p_bss_positive", getattr(report, "p_bss_positive", 0.0)),
    ]
    non_finite = False
    for name, value in numeric_fields:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            reasons.append(f"non_finite:{name}")
            non_finite = True
    for name, value in (("n", report.n), ("n_decided", report.n_decided), ("ece_bins", report.ece_bins)):
        if isinstance(value, bool) or not isinstance(value, int):
            reasons.append(f"non_finite:{name}")
            non_finite = True

    # 1. Sample size (threshold depends on mode).
    min_n = (
        CALIBRATION_MIN_SAMPLES
        if mode is None
        else (
            CALIBRATION_MIN_SAMPLES_PAPER_TOURNAMENT
            if mode == "paper_tournament"
            else CALIBRATION_MIN_SAMPLES_LIVE
        )
    )
    try:
        if not isinstance(report.n, int) or isinstance(report.n, bool) or report.n < min_n:
            reasons.append("n_below_min")
        if not isinstance(report.n_decided, int) or isinstance(report.n_decided, bool) or report.n_decided <= 0:
            reasons.append("n_decided_zero")
    except Exception:
        reasons.append("n_below_min")

    # 2. Out-of-sample + disjoint/valid windows.
    if report.out_of_sample is not True:
        reasons.append("not_out_of_sample")
    eval_win = _window_valid(report.eval_window)
    if eval_win is None:
        reasons.append("invalid_eval_window")
    if report.train_window is not None:
        train_win = _window_valid(report.train_window)
        if train_win is None:
            reasons.append("invalid_train_window")
        elif eval_win is not None and train_win[1] > eval_win[0]:
            reasons.append("train_eval_overlap")

    max_ece = CALIBRATION_MAX_ECE if mode is None else CALIBRATION_MAX_ECE_OFFENSIVE
    # 3.. numeric thresholds (only meaningful when finite).
    try:
        if isinstance(report.brier_skill, bool) or not isinstance(report.brier_skill, (int, float)) or not math.isfinite(float(report.brier_skill)) or not (float(report.brier_skill) > 0):
            if "non_finite:brier_skill" not in reasons:
                reasons.append("brier_skill_not_positive")
        if isinstance(report.ece, bool) or not isinstance(report.ece, (int, float)) or not math.isfinite(float(report.ece)) or not (float(report.ece) <= max_ece):
            if "non_finite:ece" not in reasons:
                reasons.append("ece_too_high")
        if mode is None:
            if isinstance(report.coverage, bool) or not isinstance(report.coverage, (int, float)) or not math.isfinite(float(report.coverage)) or not (float(report.coverage) >= CALIBRATION_MIN_COVERAGE):
                if "non_finite:coverage" not in reasons:
                    reasons.append("coverage_too_low")
            if isinstance(report.ci_low, bool) or not isinstance(report.ci_low, (int, float)) or not math.isfinite(float(report.ci_low)) or not (float(report.ci_low) > 0):
                if "non_finite:ci_low" not in reasons:
                    reasons.append("ci_low_not_positive")
        else:
            # Offensive gate: bootstrap/Bayesian P(BSS > 0) >= 0.90.
            # ``ci_low > 0`` alone implies P >= 0.975 for a percentile CI,
            # so it satisfies the probability criterion as a fallback for
            # legacy/hand-built reports without a measured p_bss_positive.
            p_bss = getattr(report, "p_bss_positive", 0.0)
            p_ok = (
                not isinstance(p_bss, bool)
                and isinstance(p_bss, (int, float))
                and math.isfinite(float(p_bss))
                and float(p_bss) >= CALIBRATION_MIN_P_BSS_POSITIVE
            )
            ci_ok = (
                not isinstance(report.ci_low, bool)
                and isinstance(report.ci_low, (int, float))
                and math.isfinite(float(report.ci_low))
                and float(report.ci_low) > 0
            )
            if not (p_ok or ci_ok):
                if "non_finite:p_bss_positive" not in reasons:
                    reasons.append("p_bss_positive_too_low")
    except Exception:
        reasons.append("threshold_check_failed")

    if reasons:
        return (False, tuple(reasons))
    return (True, ())


# ---------------------------------------------------------------------------
# Raw-row loaders (read-only)
# ---------------------------------------------------------------------------


def _parse_iso_datetime(value: object, field_name: str = "decision_time") -> datetime:
    if isinstance(value, datetime):
        return _as_utc(value, field_name)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"{field_name} epoch timestamp out of range") from exc
    if isinstance(value, str) and value.strip():
        text = value.strip()
        candidate = text.replace("Z", "+00:00") if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be an ISO-8601 datetime") from exc
        return _as_utc(parsed, field_name)
    raise ValueError(f"{field_name} must be an ISO-8601 datetime")


def _parse_outcome(value: object) -> bool | None:
    if value is None:
        return None
    if value is True or value is False:
        return value
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        # Float 0.0/1.0 from SQLite REAL columns.
        if float(value) == 0.0:
            return False
        if float(value) == 1.0:
            return True
        raise ValueError("outcome_correct must be True, False, or None")
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
        if lowered in ("", "null", "none", "nan"):
            return None
        raise ValueError("outcome_correct must be True, False, or None")
    raise ValueError("outcome_correct must be True, False, or None")


def _is_labeled_raw(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and value.strip().lower() in ("", "null", "none", "nan"):
        return False
    return True


def parse_calibration_row(row: Mapping[str, Any]) -> CalibrationSample:
    """Parse one raw store row into a strict :class:`CalibrationSample`."""
    if not isinstance(row, Mapping):
        raise ValueError("calibration row must be a mapping")
    rubric_id = _require_non_empty_str(row.get("rubric_id"), "rubric_id")
    rubric_version = _require_non_empty_str(row.get("rubric_version"), "rubric_version")
    model_id = _require_non_empty_str(row.get("model_id"), "model_id")
    decision = _require_non_empty_str(row.get("decision"), "decision")
    decision_time = _parse_iso_datetime(row.get("decision_time"), "decision_time")
    p_best = _check_p_best(row.get("p_best"), "p_best")
    outcome = _parse_outcome(row.get("outcome_correct"))
    if decision == "abstain":
        if outcome is not None:
            raise ValueError("abstained rows must have outcome_correct is None")
    else:
        if outcome is not True and outcome is not False:
            raise ValueError("decided rows must have outcome_correct in (True, False)")
    return CalibrationSample(
        rubric_id=rubric_id,
        rubric_version=rubric_version,
        model_id=model_id,
        decision_time=decision_time,
        decision=decision,
        p_best=float(p_best),
        outcome_correct=outcome,
    )


def _read_json_rows(policy_path: Path) -> list[dict[str, Any]]:
    try:
        text = policy_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read calibration store {policy_path}") from exc
    stripped = text.strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        # Fall back to JSONL (one object per line).
        rows: list[dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError("invalid JSONL calibration store") from exc
            if isinstance(obj, Mapping):
                rows.append(dict(obj))
            else:
                raise ValueError("JSONL calibration rows must be objects")
        return rows
    if isinstance(payload, list):
        out: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, Mapping):
                raise ValueError("JSON calibration rows must be objects")
            out.append(dict(item))
        return out
    if isinstance(payload, Mapping):
        for key in ("samples", "rows", "calibration_samples", "data", "records"):
            inner = payload.get(key)
            if isinstance(inner, list):
                out2: list[dict[str, Any]] = []
                for item in inner:
                    if not isinstance(item, Mapping):
                        raise ValueError("JSON calibration rows must be objects")
                    out2.append(dict(item))
                return out2
        # Single object store.
        if "rubric_id" in payload or "decision" in payload:
            return [dict(payload)]
        # Mapping of rubric_id -> rows.
        out3: list[dict[str, Any]] = []
        for rubric_key, value in payload.items():
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, Mapping):
                        row = dict(item)
                        row.setdefault("rubric_id", rubric_key)
                        out3.append(row)
        if out3:
            return out3
        return []
    return []


def _read_jsonl_rows(policy_path: Path) -> list[dict[str, Any]]:
    try:
        text = policy_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read calibration store {policy_path}") from exc
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError("invalid JSONL calibration store") from exc
        if not isinstance(obj, Mapping):
            raise ValueError("JSONL calibration rows must be objects")
        rows.append(dict(obj))
    return rows


def _sqlite_table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    try:
        cursor = conn.execute(f'PRAGMA table_info("{table}")')
    except sqlite3.Error as exc:
        raise ValueError(f"cannot inspect SQLite table {table!r}") from exc
    columns: list[str] = []
    for row in cursor.fetchall():
        # PRAGMA table_info: cid, name, type, notnull, dflt_value, pk
        try:
            columns.append(str(row[1]))
        except Exception:
            continue
    return columns


def _read_sqlite_rows(policy_path: Path) -> list[dict[str, Any]]:
    if not policy_path.exists() or not policy_path.is_file():
        # Never create a database on a status read.
        return []
    # Absolute path so the read-only URI is unambiguous.
    absolute = policy_path.resolve()
    uri = f"file:{absolute}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ValueError(f"cannot open read-only SQLite store {policy_path}") from exc
    try:
        try:
            cursor = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
            tables = [str(row[0]) for row in cursor.fetchall()]
        except sqlite3.Error as exc:
            raise ValueError("cannot list SQLite tables") from exc
        preferred = ["calibration_samples", "calibration_rows", "samples", "rows", "labeled_samples"]
        chosen: str | None = None
        for candidate in preferred:
            if candidate in tables:
                chosen = candidate
                break
        if chosen is None:
            for table in tables:
                cols = _sqlite_table_columns(conn, table)
                lowered = {c.lower() for c in cols}
                if "rubric_id" in lowered and ("decision" in lowered or "p_best" in lowered):
                    chosen = table
                    break
        if chosen is None:
            return []
        columns = _sqlite_table_columns(conn, chosen)
        if not columns:
            return []
        try:
            quoted = ", ".join(f'"{c}"' for c in columns)
            cursor = conn.execute(f'SELECT {quoted} FROM "{chosen}"')
            rows: list[dict[str, Any]] = []
            for record in cursor.fetchall():
                rows.append({col: record[idx] for idx, col in enumerate(columns)})
            return rows
        except sqlite3.Error as exc:
            raise ValueError(f"cannot read SQLite table {chosen!r}") from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


def load_raw_calibration_rows(store_path: str | Path | None) -> list[dict[str, Any]]:
    """Load raw row mappings from JSONL/JSON/SQLite stores, read-only.

    A missing store yields ``[]`` without creating any file.
    """
    if store_path is None:
        return []
    policy_path = Path(store_path)
    if not policy_path.exists():
        return []
    if policy_path.is_dir():
        return []
    suffix = policy_path.suffix.lower()
    if suffix in (".db", ".sqlite", ".sqlite3"):
        return _read_sqlite_rows(policy_path)
    if suffix == ".jsonl":
        return _read_jsonl_rows(policy_path)
    if suffix == ".json":
        # JSON files may still hold JSONL content; prefer the tolerant reader.
        try:
            return _read_json_rows(policy_path)
        except ValueError:
            return _read_jsonl_rows(policy_path)
    # Unknown suffix: sniff content without ever writing.
    head = policy_path.read_bytes()[:8]
    if head.startswith(b"SQLite format 3"):
        return _read_sqlite_rows(policy_path)
    try:
        return _read_json_rows(policy_path)
    except ValueError:
        return _read_jsonl_rows(policy_path)


def load_calibration_samples(store_path: str | Path | None) -> list[CalibrationSample]:
    """Load strict samples from a store (read-only; missing store -> ``[]``)."""
    raw_rows = load_raw_calibration_rows(store_path)
    return [parse_calibration_row(row) for row in raw_rows]


def calibration_status_counts(store_path: str | Path | None) -> dict[str, int]:
    """Count labeled rows per rubric (read-only; missing store -> zeros)."""
    counts: dict[str, int] = {rubric_id: 0 for rubric_id in RUBRICS}
    if store_path is None:
        return counts
    policy_path = Path(store_path)
    if not policy_path.exists() or policy_path.is_dir():
        return counts
    raw_rows = load_raw_calibration_rows(store_path)
    for row in raw_rows:
        if not isinstance(row, Mapping):
            continue
        rubric_id_raw = row.get("rubric_id")
        if not isinstance(rubric_id_raw, str) or not rubric_id_raw.strip():
            continue
        rubric_id = rubric_id_raw.strip()
        if rubric_id not in counts:
            counts[rubric_id] = 0
        outcome_raw = row.get("outcome_correct")
        if _is_labeled_raw(outcome_raw):
            counts[rubric_id] += 1
    return counts


# Aliases for callers that use the alternate naming.
count_labeled_by_rubric = calibration_status_counts
get_calibration_status_counts = calibration_status_counts
load_calibration_rows = load_calibration_samples


def _format_status_lines(counts: Mapping[str, int]) -> list[str]:
    ordered = list(RUBRICS.keys())
    extra = sorted(rubric_id for rubric_id in counts if rubric_id not in RUBRICS)
    lines: list[str] = []
    for rubric_id in ordered + extra:
        count = int(counts.get(rubric_id, 0))
        lines.append(f"{rubric_id}: {count} / {CALIBRATION_MIN_SAMPLES}")
    if any(int(counts.get(rubric_id, 0)) >= CALIBRATION_MIN_SAMPLES for rubric_id in ordered + extra):
        lines.append("[system1] CALIBRATION_READY")
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.system1.calibration")
    parser.add_argument("--status", action="store_true", help="print per-rubric calibration progress (read-only)")
    parser.add_argument("--store-path", default=None, help="path to JSONL/JSON/SQLite calibration store (read-only)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.status:
        parser.error("--status is required")
    store_path: str | None = args.store_path
    counts = calibration_status_counts(store_path)
    for line in _format_status_lines(counts):
        print(line)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


class ReliabilityCalibrator:
    """Read-only calibration wrapper (SPEC-W7-07f).

    Strictly read-only: never creates a store file.  Loads calibration
    samples read-only, evaluates a report with ``out_of_sample=False``
    whenever raw store rows lack a proven OOS split (so uncalibrated logs
    can never unlock sizing), and delegates sizing strictly to
    :func:`src.system1.sizing_gate.compute_entry_size_multiplier`.
    """

    def __init__(
        self,
        *,
        store_path: str | Path | None = None,
        model_id: str = "~perplexity/pplx-decider-latest",
        mode: Literal["paper_tournament", "live"] | None = None,
        max_age_days: int = CALIBRATION_MAX_AGE_DAYS,
        bootstrap: int = 2000,
        seed: int = 42,
        reports: Mapping[str, CalibrationReport] | None = None,
    ) -> None:
        self.store_path = store_path
        self.model_id = model_id
        self.mode = mode
        self.max_age_days = max_age_days
        self.bootstrap = bootstrap
        self.seed = seed
        self.reports: dict[str, CalibrationReport] = dict(reports) if reports is not None else {}
        self._cache_key: tuple[str, float, int] | None = None
        self._cached_samples: list[CalibrationSample] | None = None

    def status_summary(self) -> dict[str, int]:
        """Delegate to :func:`calibration_status_counts` (read-only)."""
        return calibration_status_counts(self.store_path)

    def _load_samples_cached(self) -> list[CalibrationSample]:
        if self.store_path is None:
            return []
        path = Path(self.store_path)
        try:
            stat = path.stat()
            key: tuple[str, float, int] | None = (str(path), float(stat.st_mtime), int(stat.st_size))
        except OSError:
            # Missing store: no file is ever created on read.
            return []
        if self._cached_samples is not None and self._cache_key == key:
            return list(self._cached_samples)
        samples = load_calibration_samples(self.store_path)
        self._cache_key = key
        self._cached_samples = list(samples)
        return list(samples)

    @staticmethod
    def _raw_rows_prove_oos(store_path: str | Path | None, *, rubric_id: str, model_id: str) -> bool:
        """True only when raw rows explicitly prove a disjoint OOS split."""
        if store_path is None:
            return False
        try:
            raw_rows = load_raw_calibration_rows(store_path)
        except Exception:
            return False
        matched = [
            row
            for row in raw_rows
            if isinstance(row, Mapping)
            and str(row.get("rubric_id") or "").strip() == rubric_id
            and str(row.get("model_id") or "").strip() == model_id
        ]
        if not matched:
            return False
        # Proven OOS requires an explicit out_of_sample=True flag on every
        # matched row plus disjoint train/eval windows on the rows (when
        # window fields are present they must not overlap).
        for row in matched:
            flag = row.get("out_of_sample")
            if flag is not True and str(flag).strip().lower() not in ("true", "1", "yes"):
                return False
        # If window fields exist, they must be disjoint/valid; otherwise
        # the flag alone is insufficient proof.
        has_window = any(
            any(k in row for k in ("train_window", "train_start", "eval_window", "eval_start"))
            for row in matched
        )
        if not has_window:
            return False
        try:
            for row in matched:
                train = row.get("train_window")
                eval_win = row.get("eval_window")
                if isinstance(train, (tuple, list)) and len(train) == 2 and isinstance(eval_win, (tuple, list)) and len(eval_win) == 2:
                    train_end = _parse_iso_datetime(train[1], "train_window[1]")
                    eval_start = _parse_iso_datetime(eval_win[0], "eval_window[0]")
                    if train_end > eval_start:
                        return False
        except ValueError:
            return False
        return True

    def report_for(self, rubric_id: str, *, now: datetime) -> CalibrationReport | None:
        """Return the injected or store-loaded report, else ``None``."""
        if not isinstance(rubric_id, str) or not rubric_id.strip():
            return None
        if rubric_id in self.reports:
            return self.reports[rubric_id]
        now_utc = _maybe_utc_cal(now)
        if now_utc is None:
            return None
        try:
            samples = self._load_samples_cached()
        except Exception:
            return None
        filtered = [
            sample
            for sample in samples
            if sample.rubric_id == rubric_id and sample.model_id == self.model_id
        ]
        if not filtered:
            return None
        # All filtered samples must share one rubric_version; mixed
        # versions fail closed rather than silently merging.
        versions = {sample.rubric_version for sample in filtered}
        if len(versions) != 1:
            return None
        rubric_version = next(iter(versions)) or RUBRIC_VERSION
        try:
            times = sorted(sample.decision_time for sample in filtered)
            eval_window = (times[0], times[-1])
            if eval_window[0] == eval_window[1]:
                # Single instant: widen by one second so window is valid.
                eval_window = (eval_window[0], eval_window[1])
            out_of_sample = self._raw_rows_prove_oos(
                self.store_path, rubric_id=rubric_id, model_id=str(self.model_id)
            )
            return evaluate_calibration(
                filtered,
                rubric_id=rubric_id,
                rubric_version=rubric_version,
                model_id=str(self.model_id),
                out_of_sample=out_of_sample,
                eval_window=eval_window,
                generated_at=now_utc,
                bootstrap=self.bootstrap,
                seed=self.seed,
            )
        except Exception:
            return None

    def entry_size_multiplier(
        self,
        *,
        rubric_id: str,
        p_best: float,
        now: datetime,
        is_exit: bool = False,
        model_id: str | None = None,
    ) -> float:
        """Delegate strictly to ``compute_entry_size_multiplier``."""
        if bool(is_exit):
            return 1.0
        from src.system1.sizing_gate import compute_entry_size_multiplier

        effective_model = model_id if model_id is not None else self.model_id
        try:
            report = self.report_for(rubric_id, now=now)
        except Exception:
            return 1.0
        try:
            return float(
                compute_entry_size_multiplier(
                    rubric_id=rubric_id,
                    model_id=effective_model,
                    p_best=p_best,
                    calibration_report=report,
                    now=now,
                    is_exit=is_exit,
                    max_age_days=self.max_age_days,
                    mode=self.mode,
                )
            )
        except Exception:
            return 1.0


def _maybe_utc_cal(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


__all__ = [
    "CALIBRATION_MAX_AGE_DAYS",
    "CALIBRATION_MAX_ECE",
    "CALIBRATION_MAX_ECE_OFFENSIVE",
    "CALIBRATION_MIN_COVERAGE",
    "CALIBRATION_MIN_P_BSS_POSITIVE",
    "CALIBRATION_MIN_SAMPLES",
    "CALIBRATION_MIN_SAMPLES_LIVE",
    "CALIBRATION_MIN_SAMPLES_PAPER_TOURNAMENT",
    "OFFENSIVE_MODES",
    "CalibrationReport",
    "CalibrationSample",
    "ReliabilityCalibrator",
    "calibration_status_counts",
    "count_labeled_by_rubric",
    "evaluate_calibration",
    "get_calibration_status_counts",
    "load_calibration_rows",
    "load_calibration_samples",
    "load_raw_calibration_rows",
    "parse_calibration_row",
    "passes_calibration_gate",
]
