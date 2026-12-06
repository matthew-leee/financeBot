"""SPEC-W5-03: out-of-sample calibration harness & locked sizing (100% offline)."""

from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.system1.calibration import (
    CALIBRATION_MAX_AGE_DAYS,
    CALIBRATION_MAX_ECE,
    CALIBRATION_MIN_COVERAGE,
    CALIBRATION_MIN_SAMPLES,
    CalibrationReport,
    CalibrationSample,
    calibration_status_counts,
    evaluate_calibration,
    load_calibration_samples,
    load_raw_calibration_rows,
    parse_calibration_row,
    passes_calibration_gate,
)
from src.system1.rubrics import DECISION_MIN_PROB, RUBRICS, RUBRIC_VERSION
from src.system1.sizing_gate import compute_entry_size_multiplier

MODEL = "~perplexity/pplx-decider-latest"
PROJECT_ROOT = Path(__file__).resolve().parents[2]

EVAL_START = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
EVAL_END = datetime(2026, 11, 20, 0, 0, 0, tzinfo=timezone.utc)
TRAIN_START = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
TRAIN_END = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
GENERATED = datetime(2026, 11, 21, 0, 0, 0, tzinfo=timezone.utc)


def _sample(*, decision="authentic", p_best=0.9, outcome=True, day=1, rubric="catalyst_authenticity", abstain=False):
    stamp = EVAL_START + timedelta(days=day, hours=1)
    if abstain:
        return CalibrationSample(
            rubric_id=rubric, rubric_version=RUBRIC_VERSION, model_id=MODEL,
            decision_time=stamp, decision="abstain", p_best=float(p_best), outcome_correct=None,
        )
    return CalibrationSample(
        rubric_id=rubric, rubric_version=RUBRIC_VERSION, model_id=MODEL,
        decision_time=stamp, decision=decision, p_best=float(p_best), outcome_correct=bool(outcome),
    )


def _passing_samples(n=260, rubric="catalyst_authenticity"):
    samples = []
    days = 10
    per_day = n // days
    remainder = n - per_day * days
    seq = 0
    for d in range(days):
        count = per_day + (remainder if d == days - 1 else 0)
        for i in range(count):
            seq += 1
            # Alternate True/False; p mirrors outcome so Brier/ECE stay excellent.
            want_true = (seq % 2) == 0
            p = 0.95 if want_true else 0.05
            samples.append(_sample(decision=("authentic" if want_true else "not_authentic"), p_best=p, outcome=want_true, day=d + 1, rubric=rubric))
    return samples


def _passing_report(**overrides):
    samples = overrides.pop("samples", None)
    if samples is None:
        samples = _passing_samples()
    params = {
        "rubric_id": "catalyst_authenticity",
        "rubric_version": RUBRIC_VERSION,
        "model_id": MODEL,
        "out_of_sample": True,
        "eval_window": (EVAL_START, EVAL_END),
        "train_window": (TRAIN_START, TRAIN_END),
        "generated_at": GENERATED,
        "kappa": 1.0,
        "bootstrap": 200,
        "seed": 42,
    }
    params.update(overrides)
    return evaluate_calibration(samples, **params)


def _raw_rows(samples):
    rows = []
    for s in samples:
        rows.append({
            "rubric_id": s.rubric_id, "rubric_version": s.rubric_version, "model_id": s.model_id,
            "decision_time": s.decision_time.isoformat(), "decision": s.decision,
            "p_best": s.p_best, "outcome_correct": s.outcome_correct,
        })
    return rows


def test_brier_skill_ece_and_confusion_known_answers():
    samples = [
        _sample(decision="authentic", p_best=0.9, outcome=True, day=1),
        _sample(decision="authentic", p_best=0.9, outcome=True, day=1),
        _sample(decision="not_authentic", p_best=0.3, outcome=False, day=2),
        _sample(decision="not_authentic", p_best=0.3, outcome=False, day=2),
        _sample(abstain=True, p_best=0.4, day=3),
    ]
    report = evaluate_calibration(
        samples, rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
        model_id=MODEL, out_of_sample=True, eval_window=(EVAL_START, EVAL_END),
        train_window=(TRAIN_START, TRAIN_END), n_bins=10, bootstrap=50, seed=42, generated_at=GENERATED,
    )
    assert report.n == 5
    assert report.n_decided == 4
    assert report.coverage == pytest.approx(0.8)
    assert report.abstention_rate == pytest.approx(0.2)
    # Brier = (0.01*2 + 0.09*2)/4 = 0.05; baseline 0.25; skill 0.8
    assert report.brier == pytest.approx(0.05, abs=1e-12)
    assert report.brier_baseline == pytest.approx(0.25, abs=1e-12)
    assert report.brier_skill == pytest.approx(0.8, abs=1e-12)
    # ECE = 0.5*|0.9-1| + 0.5*|0.3-0| = 0.20
    assert report.ece == pytest.approx(0.20, abs=1e-12)
    assert report.ece_bins == 10
    assert report.confusion["authentic"] == {"correct": 2, "incorrect": 0}
    assert report.confusion["not_authentic"] == {"correct": 0, "incorrect": 2}
    assert report.confusion["abstain"] == {"abstained": 1}
    # Malformed inputs fail closed.
    with pytest.raises(ValueError):
        evaluate_calibration([_sample(p_best=1.5)], rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                             model_id=MODEL, out_of_sample=True, eval_window=(EVAL_START, EVAL_END))
    with pytest.raises(ValueError):
        bad = CalibrationSample("catalyst_authenticity", RUBRIC_VERSION, MODEL, EVAL_START, "authentic", 0.9, None)
        evaluate_calibration([bad], rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                             model_id=MODEL, out_of_sample=True, eval_window=(EVAL_START, EVAL_END))
    with pytest.raises(ValueError):
        evaluate_calibration(samples, rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                             model_id=MODEL, out_of_sample=True, eval_window=(datetime(2026, 11, 1), EVAL_END))
    # Cross-rubric / cross-version / cross-model samples must never mix in.
    base_kwargs = dict(rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                       model_id=MODEL, out_of_sample=True, eval_window=(EVAL_START, EVAL_END),
                       train_window=(TRAIN_START, TRAIN_END), generated_at=GENERATED)
    with pytest.raises(ValueError):
        evaluate_calibration([replace(samples[0], rubric_id="thesis_integrity")], **base_kwargs)
    with pytest.raises(ValueError):
        evaluate_calibration([replace(samples[0], rubric_version="9.9.9")], **base_kwargs)
    with pytest.raises(ValueError):
        evaluate_calibration([replace(samples[0], model_id="other-model")], **base_kwargs)
    # Out-of-eval_window samples (train-window leakage) must never mix in.
    with pytest.raises(ValueError):
        evaluate_calibration([replace(samples[0], decision_time=TRAIN_START + timedelta(hours=1))], **base_kwargs)
    with pytest.raises(ValueError):
        evaluate_calibration([replace(samples[0], decision_time=EVAL_END + timedelta(days=1))], **base_kwargs)


def test_day_blocked_bootstrap_ci_deterministic():
    samples = _passing_samples(n=200)
    kwargs = dict(rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION, model_id=MODEL,
                  out_of_sample=True, eval_window=(EVAL_START, EVAL_END), train_window=(TRAIN_START, TRAIN_END),
                  bootstrap=200, seed=42, generated_at=GENERATED)
    first = evaluate_calibration(samples, **kwargs)
    second = evaluate_calibration(samples, **kwargs)
    assert first.ci_low == second.ci_low and first.ci_high == second.ci_high
    assert first.ci_low <= first.ci_high
    assert math.isfinite(first.ci_low) and math.isfinite(first.ci_high)
    # A passing-quality set yields a CI that excludes zero.
    assert first.ci_low > 0
    # Degenerate (no decided samples) fails closed.
    abstain_only = [CalibrationSample("catalyst_authenticity", RUBRIC_VERSION, MODEL, EVAL_START + timedelta(days=1), "abstain", 0.4, None) for _ in range(5)]
    degenerate = evaluate_calibration(abstain_only, **kwargs)
    assert degenerate.n_decided == 0
    assert degenerate.ci_low <= 0.0
    assert degenerate.brier_skill == 0.0


def test_calibration_gate_rejects_insample_overlapping_or_small_n():
    good = _passing_report()
    assert good.n >= 200 and good.n_decided > 0
    assert passes_calibration_gate(good) == (True, ())

    insample = evaluate_calibration(_passing_samples(), rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                                    model_id=MODEL, out_of_sample=False, eval_window=(EVAL_START, EVAL_END),
                                    train_window=(TRAIN_START, TRAIN_END), bootstrap=200, seed=42, generated_at=GENERATED)
    passed, reasons = passes_calibration_gate(insample)
    assert passed is False and reasons and any("out_of_sample" in r for r in reasons)

    overlap = evaluate_calibration(_passing_samples(), rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                                   model_id=MODEL, out_of_sample=True, eval_window=(EVAL_START, EVAL_END),
                                   train_window=(datetime(2026, 10, 20, tzinfo=timezone.utc), datetime(2026, 11, 10, tzinfo=timezone.utc)),
                                   bootstrap=200, seed=42, generated_at=GENERATED)
    passed, reasons = passes_calibration_gate(overlap)
    assert passed is False and any("overlap" in r for r in reasons)

    small = evaluate_calibration(_passing_samples(n=199), rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                                 model_id=MODEL, out_of_sample=True, eval_window=(EVAL_START, EVAL_END),
                                 train_window=(TRAIN_START, TRAIN_END), bootstrap=200, seed=42, generated_at=GENERATED)
    passed, reasons = passes_calibration_gate(small)
    assert passed is False and any("n_below_min" in r for r in reasons)

    # Remaining gates: skill / ECE / coverage / CI.
    assert passes_calibration_gate(replace(good, brier_skill=0.0))[0] is False
    assert passes_calibration_gate(replace(good, ece=0.5))[0] is False
    assert passes_calibration_gate(replace(good, coverage=0.5))[0] is False
    assert passes_calibration_gate(replace(good, ci_low=0.0))[0] is False
    assert passes_calibration_gate(replace(good, brier=float("nan")))[0] is False


def test_calibration_recomputation_from_raw_rows_exact(tmp_path):
    samples = _passing_samples(n=220)
    direct = _passing_report(samples=samples)
    rows = _raw_rows(samples)

    # JSONL round-trip.
    jsonl_path = tmp_path / "calibration.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    loaded = load_calibration_samples(jsonl_path)
    assert len(loaded) == len(samples)
    recomputed = _passing_report(samples=loaded, generated_at=GENERATED)
    assert recomputed.n == direct.n and recomputed.n_decided == direct.n_decided
    assert recomputed.brier == direct.brier and recomputed.brier_baseline == direct.brier_baseline
    assert recomputed.brier_skill == direct.brier_skill and recomputed.ece == direct.ece
    assert recomputed.confusion == direct.confusion
    assert recomputed.coverage == direct.coverage and recomputed.abstention_rate == direct.abstention_rate
    assert recomputed.ci_low == direct.ci_low and recomputed.ci_high == direct.ci_high

    # JSON array round-trip.
    json_path = tmp_path / "calibration.json"
    json_path.write_text(json.dumps(rows), encoding="utf-8")
    assert load_raw_calibration_rows(json_path) == rows
    assert load_calibration_samples(json_path)[0].decision_time == samples[0].decision_time
    json_recomputed = _passing_report(samples=load_calibration_samples(json_path))
    assert json_recomputed.brier == direct.brier and json_recomputed.ece == direct.ece

    # SQLite round-trip (read-only reads; the file lives only in tmp_path).
    db_path = tmp_path / "calibration.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE calibration_samples (rubric_id TEXT, rubric_version TEXT, model_id TEXT, decision_time TEXT, decision TEXT, p_best REAL, outcome_correct INTEGER)")
    conn.executemany("INSERT INTO calibration_samples VALUES (?,?,?,?,?,?,?)",
                     [(r["rubric_id"], r["rubric_version"], r["model_id"], r["decision_time"], r["decision"], r["p_best"], None if r["outcome_correct"] is None else int(r["outcome_correct"])) for r in rows])
    conn.commit()
    conn.close()
    from pathlib import Path as _P
    uri = f"file:{db_path.resolve()}?mode=ro"
    probe = sqlite3.connect(uri, uri=True)
    probe.close()
    sql_recomputed = _passing_report(samples=load_calibration_samples(db_path))
    assert sql_recomputed.brier == direct.brier and sql_recomputed.ece == direct.ece
    assert sql_recomputed.confusion == direct.confusion
    # Status counting is consistent across encodings.
    assert calibration_status_counts(jsonl_path)["catalyst_authenticity"] == len(samples)
    assert calibration_status_counts(db_path)["catalyst_authenticity"] == len(samples)
    # Missing rubric_version / model_id must fail closed (no silent defaults).
    good_row = dict(rows[0])
    missing_version = {k: v for k, v in good_row.items() if k != "rubric_version"}
    with pytest.raises(ValueError):
        parse_calibration_row(missing_version)
    missing_model = {k: v for k, v in good_row.items() if k != "model_id"}
    with pytest.raises(ValueError):
        parse_calibration_row(missing_model)
    with pytest.raises(ValueError):
        parse_calibration_row({**good_row, "rubric_version": ""})
    with pytest.raises(ValueError):
        parse_calibration_row({**good_row, "model_id": ""})


def _run_cli(args):
    return subprocess.run([sys.executable, "-m", "src.system1.calibration", *args],
                          cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=60,
                          env={"PATH": __import__("os").environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"})


def test_calibration_cli_status_prints_progress_and_ready_marker(tmp_path):
    assert CALIBRATION_MIN_SAMPLES == 200 and CALIBRATION_MAX_ECE == pytest.approx(0.10)
    assert CALIBRATION_MIN_COVERAGE == pytest.approx(0.70) and CALIBRATION_MAX_AGE_DAYS == 30
    samples_small = _passing_samples(n=50)
    small_path = tmp_path / "small.jsonl"
    small_path.write_text("\n".join(json.dumps(r) for r in _raw_rows(samples_small)) + "\n", encoding="utf-8")
    result = _run_cli(["--status", "--store-path", str(small_path)])
    assert result.returncode == 0, result.stderr
    for rubric_id in RUBRICS:
        assert f"{rubric_id}:" in result.stdout
    assert "catalyst_authenticity: 50 / 200" in result.stdout
    assert "[system1] CALIBRATION_READY" not in result.stdout

    ready_samples = _passing_samples(n=210, rubric="thesis_integrity")
    ready_path = tmp_path / "ready.jsonl"
    ready_path.write_text("\n".join(json.dumps(r) for r in _raw_rows(ready_samples)) + "\n", encoding="utf-8")
    result2 = _run_cli(["--status", "--store-path", str(ready_path)])
    assert result2.returncode == 0, result2.stderr
    assert "thesis_integrity: 210 / 200" in result2.stdout
    assert "[system1] CALIBRATION_READY" in result2.stdout

    # Missing store path: zeros, exit 0, nothing created.
    missing = tmp_path / "does-not-exist.jsonl"
    result3 = _run_cli(["--status", "--store-path", str(missing)])
    assert result3.returncode == 0, result3.stderr
    assert not missing.exists()
    for rubric_id in RUBRICS:
        assert f"{rubric_id}: 0 / 200" in result3.stdout
    # No flag at all also prints zeros and creates nothing.
    result4 = _run_cli(["--status"])
    assert result4.returncode == 0, result4.stderr
    assert "catalyst_authenticity: 0 / 200" in result4.stdout

    # Read-only: an existing SQLite store must be byte-identical after --status.
    db_path = tmp_path / "status.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE calibration_samples (rubric_id TEXT, rubric_version TEXT, model_id TEXT, decision_time TEXT, decision TEXT, p_best REAL, outcome_correct INTEGER)")
    conn.executemany("INSERT INTO calibration_samples VALUES (?,?,?,?,?,?,?)",
                     [(r["rubric_id"], r["rubric_version"], r["model_id"], r["decision_time"], r["decision"], r["p_best"], int(r["outcome_correct"])) for r in _raw_rows(_passing_samples(n=10))])
    conn.commit()
    conn.close()
    before = db_path.read_bytes()
    result5 = _run_cli(["--status", "--store-path", str(db_path)])
    assert result5.returncode == 0, result5.stderr
    assert db_path.read_bytes() == before
    assert not list(tmp_path.glob("*.db-wal")) and not list(tmp_path.glob("*.db-shm"))


def test_sizing_gate_locked_one_point_zero_before_calibration():
    now = GENERATED + timedelta(days=1)
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.95,
                                         calibration_report=None, now=now) == 1.0
    # Failing gate (small n) stays locked even with extreme confidence.
    small_report = evaluate_calibration(_passing_samples(n=50), rubric_id="catalyst_authenticity", rubric_version=RUBRIC_VERSION,
                                        model_id=MODEL, out_of_sample=True, eval_window=(EVAL_START, EVAL_END),
                                        train_window=(TRAIN_START, TRAIN_END), generated_at=GENERATED, kappa=2.0, bootstrap=50)
    assert passes_calibration_gate(small_report)[0] is False
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.99,
                                         calibration_report=small_report, now=now) == 1.0


def test_sizing_gate_post_calibration_bounds_staleness_mismatch_and_exits(tmp_path):
    report = _passing_report(kappa=1.0)
    assert passes_calibration_gate(report) == (True, ())
    now = GENERATED + timedelta(days=1)

    # Exact formula inside bounds.
    mid = 1.0 + 1.0 * (0.80 - DECISION_MIN_PROB)
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.80,
                                         calibration_report=report, now=now) == pytest.approx(mid)
    # Bounds clip at 1.5 / 0.5.
    hot = _passing_report(kappa=10.0)
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=1.0,
                                         calibration_report=hot, now=now) == 1.5
    cold = _passing_report(kappa=10.0)
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.0,
                                         calibration_report=cold, now=now) == 0.5

    # Stale / future / naive lock back to 1.0.
    stale_now = GENERATED + timedelta(days=CALIBRATION_MAX_AGE_DAYS + 1)
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.95,
                                         calibration_report=report, now=stale_now) == 1.0
    future_now = GENERATED - timedelta(days=1)
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.95,
                                         calibration_report=report, now=future_now) == 1.0
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.95,
                                         calibration_report=report, now=datetime(2026, 11, 22)) == 1.0
    naive_gen = replace(report, generated_at=datetime(2026, 11, 21))
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.95,
                                         calibration_report=naive_gen, now=now) == 1.0

    # Mismatch + exits + invalid inputs lock to 1.0.
    assert compute_entry_size_multiplier(rubric_id="macro_regime_alignment", model_id=MODEL, p_best=0.95,
                                         calibration_report=report, now=now) == 1.0
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id="perplexity/pplx-decider-other", p_best=0.95,
                                         calibration_report=report, now=now) == 1.0
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.95,
                                         calibration_report=report, now=now, is_exit=True) == 1.0
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=float("nan"),
                                         calibration_report=report, now=now) == 1.0
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=1.5,
                                         calibration_report=report, now=now) == 1.0
    bad_kappa = replace(report, kappa=float("inf"))
    assert compute_entry_size_multiplier(rubric_id="catalyst_authenticity", model_id=MODEL, p_best=0.95,
                                         calibration_report=bad_kappa, now=now) == 1.0
    # --status on a missing .db path never creates a database file.
    missing_db = tmp_path / "missing.db"
    cli_result = _run_cli(["--status", "--store-path", str(missing_db)])
    assert cli_result.returncode == 0, cli_result.stderr
    assert not missing_db.exists()
    assert not list(tmp_path.glob("*.db"))
    assert CalibrationReport is not None
