"""SPEC-W7-05 System 1 offense (100% offline, no live network, tmp only).

Covers: ``_gate_passed`` for Wave 3 4-gate ``IntelEvent`` payloads,
signed offensive rubrics + ``signed_conviction_score``, and the
``paper_tournament`` / ``live`` Bayesian calibration unlock (``n>=60/100``,
``ECE<=0.08``, ``P(BSS>0)>=0.90``) with exits locked at ``1.0x``.
Wave 5 behavior (4 rubrics, legacy gate/thresholds) must stay intact.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.intel.models import (
    FilterVerdict,
    GateResult,
    IntelEvent,
    compute_content_hash,
    compute_event_id,
)
from src.system1.calibration import (
    CALIBRATION_MAX_ECE,
    CALIBRATION_MAX_ECE_OFFENSIVE,
    CALIBRATION_MIN_P_BSS_POSITIVE,
    CALIBRATION_MIN_SAMPLES,
    CALIBRATION_MIN_SAMPLES_LIVE,
    CALIBRATION_MIN_SAMPLES_PAPER_TOURNAMENT,
    CalibrationSample,
    evaluate_calibration,
    passes_calibration_gate,
)
from src.system1.rubrics import (
    ALL_RUBRICS,
    DECISION_MIN_PROB,
    OFFENSIVE_RUBRICS,
    RUBRICS,
    RUBRIC_VERSION,
    SIGNED_RUBRICS,
    RubricVerdict,
    build_rubric_request,
    evaluate_rubric,
    map_choice_decision,
    map_verdict_action,
    signed_conviction_score,
)
from src.system1.sizing_gate import compute_entry_size_multiplier
from src.system1.triggers import TriggerReason, _gate_passed, collect_triggers

NOW = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
MODEL = "~perplexity/pplx-decider-latest"


def _event(event_id, available_at, *, entity_ids=("equity:US:AAA",), **extra):
    payload = {
        "event_id": event_id,
        "available_at": available_at,
        "entity_ids": entity_ids,
    }
    payload.update(extra)
    return SimpleNamespace(**payload)


def _verdict(passed: bool) -> FilterVerdict:
    decided = NOW - timedelta(minutes=2)
    gates = tuple(
        GateResult(gate=g, passed=passed, reason="test", detail={})
        for g in (1, 2, 3, 4)
    )
    return FilterVerdict(
        event_id="evt-1",
        passed=passed,
        gate_results=gates,
        filter_version="4g-v1",
        ontology_version="1.0.0",
        confidence=0.9,
        causal_horizon="10d",
        novelty=0.5,
        decided_at=decided,
    )


# ---------------------------------------------------------------------------
# 1. _gate_passed: 4-gate-stamped Wave 3 payloads, fail closed otherwise
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "event",
    [
        _event("a", NOW, gate_passed=True),
        _event("a", NOW, passed=True),
        _event("a", NOW, verdict="PASS"),
        _event("a", NOW, verdict=" pass "),
        _event("a", NOW, verdict={"passed": True}),
        _event("a", NOW, verdict=SimpleNamespace(passed=True)),
        _event("a", NOW, filter_verdict=_verdict(True)),
        _event("a", NOW, filter_verdict={"passed": True}),
        _event("a", NOW, gate_verdict=_verdict(True)),
        _event("a", NOW, gate_verdict={"passed": True}),
        _event("a", NOW, metadata={"gate_passed": True}),
        _event("a", NOW, metadata={"verdict": "PASS"}),
        _event("a", NOW, metadata={"verdict": {"passed": True}}),
        _event("a", NOW, metadata={"verdict": _verdict(True)}),
        _event("a", NOW, metadata={"filter_verdict": {"passed": True}}),
    ],
)
def test_gate_passed_accepts_4gate_stamped_payloads(event):
    assert _gate_passed(event) is True


@pytest.mark.parametrize(
    "event",
    [
        _event("a", NOW),
        _event("a", NOW, gate_passed=False),
        _event("a", NOW, gate_passed=None),
        _event("a", NOW, passed=False),
        _event("a", NOW, verdict="FAIL"),
        _event("a", NOW, verdict="REJECTED"),
        _event("a", NOW, verdict=""),
        _event("a", NOW, verdict=None),
        _event("a", NOW, verdict={"passed": False}),
        _event("a", NOW, verdict={"passed": 1}),
        _event("a", NOW, verdict=SimpleNamespace(passed=False)),
        _event("a", NOW, filter_verdict=_verdict(False)),
        _event("a", NOW, filter_verdict={"passed": False}),
        _event("a", NOW, gate_verdict={"passed": False}),
        _event("a", NOW, metadata={"gate_passed": False}),
        _event("a", NOW, metadata={"verdict": "FAIL"}),
        _event("a", NOW, metadata={"verdict": {"passed": False}}),
        _event("a", NOW, metadata={}),
        _event("a", NOW, gate_passed=1),
        _event("a", NOW, gate_passed="true"),
    ],
)
def test_gate_passed_rejects_unfiltered_failed_and_ambiguous(event):
    assert _gate_passed(event) is False


def test_gate_passed_accepts_real_intel_event_with_raw_stamp():
    raw = {
        "natural_key": "w7-05-stamped",
        "macro": False,
        "filter_verdict": {"passed": True, "filter_version": "4g-v1"},
    }
    avail = NOW - timedelta(minutes=5)
    event = IntelEvent(
        event_id=compute_event_id("sec_8k", raw["natural_key"], avail),
        source="sec_8k",
        source_version="1.0.0",
        event_time=avail - timedelta(minutes=1),
        available_at=avail,
        retrieved_at=avail,
        entity_ids=("equity:US:AAA",),
        title="t",
        body="b",
        url=None,
        content_hash=compute_content_hash(raw),
        revision_id="r1",
        raw=raw,
        ontology_version="1.0.0",
        filter_version="4g-v1",
    )
    assert _gate_passed(event) is True


def test_gate_passed_rejects_bare_intel_event_without_stamp():
    raw = {"natural_key": "w7-05-bare", "macro": False}
    avail = NOW - timedelta(minutes=5)
    event = IntelEvent(
        event_id=compute_event_id("sec_8k", raw["natural_key"], avail),
        source="sec_8k",
        source_version="1.0.0",
        event_time=avail - timedelta(minutes=1),
        available_at=avail,
        retrieved_at=avail,
        entity_ids=("equity:US:AAA",),
        title="t",
        body="b",
        url=None,
        content_hash=compute_content_hash(raw),
        revision_id="r1",
        raw=raw,
        ontology_version="1.0.0",
        filter_version="4g-v1",
    )
    assert _gate_passed(event) is False


def test_collect_triggers_4gate_stamped_vs_failed():
    last_run = NOW - timedelta(hours=1)
    stamped = _event(
        "stamped", NOW - timedelta(minutes=3), filter_verdict={"passed": True}
    )
    failed = _event(
        "failed", NOW - timedelta(minutes=2), filter_verdict={"passed": False}
    )
    result = collect_triggers(
        events=[stamped, failed],
        positions={"AAA": 0.10},
        now=NOW,
        last_run=last_run,
    )
    material = [t for t in result.triggers if t.reason is TriggerReason.NEW_MATERIAL_EVENT]
    assert [(t.symbol, t.event_id) for t in material] == [("AAA", "stamped")]


# ---------------------------------------------------------------------------
# 2. Signed offensive rubrics
# ---------------------------------------------------------------------------


def test_offensive_rubrics_exact_choices_and_wave5_intact():
    assert set(RUBRICS) == {
        "catalyst_authenticity",
        "macro_regime_alignment",
        "thesis_integrity",
        "entity_disambiguation",
    }
    assert OFFENSIVE_RUBRICS["catalyst_direction"]["choices"] == (
        "bullish_catalyst", "bearish_catalyst", "abstain"
    )
    assert OFFENSIVE_RUBRICS["pm_resolution_signal"]["choices"] == (
        "resolves_yes", "resolves_no", "abstain"
    )
    assert OFFENSIVE_RUBRICS["crypto_crowding_regime"]["choices"] == (
        "squeeze_up", "squeeze_down", "abstain"
    )
    assert OFFENSIVE_RUBRICS["resolution_equivalence"]["choices"] == (
        "same", "different", "abstain"
    )
    assert set(ALL_RUBRICS) == set(RUBRICS) | set(OFFENSIVE_RUBRICS)
    assert set(SIGNED_RUBRICS) == {
        "catalyst_direction", "pm_resolution_signal", "crypto_crowding_regime"
    }
    for rubric_id, rubric in OFFENSIVE_RUBRICS.items():
        assert len(rubric["choices"]) == 3, rubric_id
        assert set(rubric["criteria"]) == set(rubric["choices"]), rubric_id
        assert all(str(v).strip() for v in rubric["criteria"].values())


def test_new_rubric_decision_action_and_request():
    assert map_choice_decision(
        "catalyst_direction",
        {"bullish_catalyst": 0.70, "bearish_catalyst": 0.10, "abstain": 0.20},
    )[0] == "bullish_catalyst"
    assert map_choice_decision(
        "pm_resolution_signal",
        {"resolves_yes": 0.10, "resolves_no": 0.70, "abstain": 0.20},
    )[0] == "resolves_no"
    assert map_choice_decision(
        "resolution_equivalence",
        {"same": 0.80, "different": 0.10, "abstain": 0.10},
    )[0] == "same"
    assert map_verdict_action("catalyst_direction", "bullish_catalyst") == "allow"
    assert map_verdict_action("catalyst_direction", "bearish_catalyst") == "block_entry"
    assert map_verdict_action("pm_resolution_signal", "resolves_yes") == "allow"
    assert map_verdict_action("pm_resolution_signal", "resolves_no") == "block_entry"
    assert map_verdict_action("crypto_crowding_regime", "squeeze_up") == "allow"
    assert map_verdict_action("crypto_crowding_regime", "squeeze_down") == "block_entry"
    assert map_verdict_action("resolution_equivalence", "same") == "allow"
    assert map_verdict_action("resolution_equivalence", "different") == "block_entry"
    request = build_rubric_request("crypto_crowding_regime", {"oi_z": 1.5})
    assert request.choices == ("squeeze_up", "squeeze_down", "abstain")
    assert request.question_key == "crypto_crowding_regime"


class _Client:
    def __init__(self, probabilities):
        self.probabilities = probabilities

    def decide(self, request):
        return SimpleNamespace(
            choice=max(self.probabilities, key=self.probabilities.get),
            choice_probabilities=dict(self.probabilities),
            model_id=MODEL,
        )


def test_evaluate_new_rubric_allow_and_veto():
    allow = evaluate_rubric(
        "catalyst_direction",
        {"text": "upgrade"},
        client=_Client({"bullish_catalyst": 0.80, "bearish_catalyst": 0.10, "abstain": 0.10}),
    )
    assert (allow.decision, allow.action) == ("bullish_catalyst", "allow")
    veto = evaluate_rubric(
        "catalyst_direction",
        {"text": "downgrade"},
        client=_Client({"bullish_catalyst": 0.10, "bearish_catalyst": 0.80, "abstain": 0.10}),
    )
    assert (veto.decision, veto.action) == ("bearish_catalyst", "block_entry")


def _rubric_verdict(rubric_id, probabilities, decision=None):
    decision = decision or max(probabilities, key=probabilities.get)
    return RubricVerdict(
        rubric_id=rubric_id,
        rubric_version=RUBRIC_VERSION,
        decision=decision,
        raw_choice=decision,
        probabilities=dict(probabilities),
        p_best=probabilities[decision],
        action=map_verdict_action(rubric_id, decision),
        resolved_entity_id=None,
        model_id=MODEL,
        event_id=None,
        reason=f"test:{decision}",
    )


def test_signed_conviction_score_scores_and_boundaries():
    bull = _rubric_verdict(
        "catalyst_direction",
        {"bullish_catalyst": 0.70, "bearish_catalyst": 0.10, "abstain": 0.20},
    )
    assert signed_conviction_score(bull) == pytest.approx(0.60)
    bear = _rubric_verdict(
        "catalyst_direction",
        {"bullish_catalyst": 0.10, "bearish_catalyst": 0.70, "abstain": 0.20},
    )
    assert signed_conviction_score(bear) == pytest.approx(-0.60)
    yes = _rubric_verdict(
        "pm_resolution_signal",
        {"resolves_yes": 0.80, "resolves_no": 0.10, "abstain": 0.10},
    )
    assert signed_conviction_score(yes) == pytest.approx(0.70)
    up = _rubric_verdict(
        "crypto_crowding_regime",
        {"squeeze_up": 0.75, "squeeze_down": 0.05, "abstain": 0.20},
    )
    assert signed_conviction_score(up) == pytest.approx(0.70)
    # Inclusive boundaries: exactly 0.60 best, exactly 0.25 abstain pass.
    boundary = _rubric_verdict(
        "catalyst_direction",
        {"bullish_catalyst": 0.60, "bearish_catalyst": 0.15, "abstain": 0.25},
    )
    assert signed_conviction_score(boundary) == pytest.approx(0.45)
    assert DECISION_MIN_PROB == 0.60


@pytest.mark.parametrize(
    "verdict",
    [
        _rubric_verdict(
            "catalyst_direction",
            {"bullish_catalyst": 0.59, "bearish_catalyst": 0.21, "abstain": 0.20},
        ),
        _rubric_verdict(
            "catalyst_direction",
            {"bullish_catalyst": 0.60, "bearish_catalyst": 0.14, "abstain": 0.26},
        ),
        _rubric_verdict(
            "catalyst_direction",
            {"bullish_catalyst": 0.40, "bearish_catalyst": 0.30, "abstain": 0.30},
        ),
        _rubric_verdict(
            "catalyst_authenticity",
            {"authentic": 0.80, "not_authentic": 0.10, "abstain": 0.10},
        ),
        _rubric_verdict(
            "thesis_integrity",
            {"intact": 0.80, "broken": 0.10, "abstain": 0.10},
        ),
        _rubric_verdict(
            "resolution_equivalence",
            {"same": 0.80, "different": 0.10, "abstain": 0.10},
        ),
        SimpleNamespace(rubric_id="catalyst_direction", probabilities={}),
        SimpleNamespace(rubric_id="catalyst_direction", probabilities={
            "bullish_catalyst": "0.8", "bearish_catalyst": 0.10, "abstain": 0.10
        }),
        SimpleNamespace(rubric_id="catalyst_direction", probabilities={
            "bullish_catalyst": 0.80, "bearish_catalyst": 0.10
        }),
        SimpleNamespace(rubric_id="unknown", probabilities={
            "bullish_catalyst": 0.80, "bearish_catalyst": 0.10, "abstain": 0.10
        }),
        None,
    ],
)
def test_signed_conviction_score_fails_closed(verdict):
    assert signed_conviction_score(verdict) == 0.0


# ---------------------------------------------------------------------------
# 3. Bayesian / offensive calibration unlock + sizing gate
# ---------------------------------------------------------------------------

EVAL_START = datetime(2026, 11, 1, tzinfo=timezone.utc)
EVAL_END = datetime(2026, 11, 20, tzinfo=timezone.utc)
TRAIN_START = datetime(2026, 10, 1, tzinfo=timezone.utc)
TRAIN_END = datetime(2026, 11, 1, tzinfo=timezone.utc)
GENERATED = datetime(2026, 11, 21, tzinfo=timezone.utc)


def _sample(*, decision, p_best, outcome, day, rubric="catalyst_direction"):
    return CalibrationSample(
        rubric_id=rubric,
        rubric_version=RUBRIC_VERSION,
        model_id=MODEL,
        decision_time=EVAL_START + timedelta(days=day, hours=1),
        decision=decision,
        p_best=float(p_best),
        outcome_correct=bool(outcome),
    )


def _quality_samples(n, rubric="catalyst_direction"):
    samples = []
    days = 10
    per_day = n // days
    remainder = n - per_day * days
    seq = 0
    labels = OFFENSIVE_RUBRICS[rubric]["choices"] if rubric in OFFENSIVE_RUBRICS else ("authentic", "not_authentic", "abstain")
    for d in range(days):
        count = per_day + (remainder if d == days - 1 else 0)
        for _ in range(count):
            seq += 1
            want_true = (seq % 2) == 0
            p = 0.95 if want_true else 0.05
            samples.append(
                _sample(
                    decision=(labels[0] if want_true else labels[1]),
                    p_best=p,
                    outcome=want_true,
                    day=d + 1,
                    rubric=rubric,
                )
            )
    return samples


def _report(n, *, rubric="catalyst_direction", **kwargs):
    params = {
        "rubric_id": rubric,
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
    params.update(kwargs)
    return evaluate_calibration(_quality_samples(n, rubric=rubric), **params)


def test_offensive_threshold_constants():
    assert CALIBRATION_MIN_SAMPLES_PAPER_TOURNAMENT == 60
    assert CALIBRATION_MIN_SAMPLES_LIVE == 100
    assert CALIBRATION_MAX_ECE_OFFENSIVE == pytest.approx(0.08)
    assert CALIBRATION_MIN_P_BSS_POSITIVE == pytest.approx(0.90)
    assert CALIBRATION_MIN_SAMPLES == 200 and CALIBRATION_MAX_ECE == pytest.approx(0.10)


def test_paper_tournament_unlock_at_n60_live_at_n100():
    paper = _report(60)
    assert paper.p_bss_positive >= 0.90
    assert paper.ece <= 0.08
    assert passes_calibration_gate(paper, mode="paper_tournament") == (True, ())
    assert passes_calibration_gate(paper, mode="live")[0] is False
    assert any("n_below_min" in r for r in passes_calibration_gate(paper, mode="live")[1])

    live = _report(100)
    assert passes_calibration_gate(live, mode="live") == (True, ())
    assert passes_calibration_gate(live, mode="paper_tournament") == (True, ())

    small = _report(59)
    assert passes_calibration_gate(small, mode="paper_tournament")[0] is False


def test_offensive_gate_ece_and_probability_conditions():
    report = _report(100)
    from dataclasses import replace

    bad_ece = replace(report, ece=0.09)
    passed, reasons = passes_calibration_gate(bad_ece, mode="paper_tournament")
    assert passed is False and any("ece_too_high" in r for r in reasons)

    low_p = replace(report, p_bss_positive=0.85, ci_low=0.0, ci_high=0.10)
    passed, reasons = passes_calibration_gate(low_p, mode="paper_tournament")
    assert passed is False and any("p_bss_positive_too_low" in r for r in reasons)

    with pytest.raises(ValueError):
        passes_calibration_gate(report, mode="bogus")  # type: ignore[arg-type]


def test_legacy_gate_unchanged():
    from dataclasses import replace

    legacy_small = _report(199, rubric="catalyst_authenticity")
    assert passes_calibration_gate(legacy_small)[0] is False
    legacy_big = _report(260, rubric="catalyst_authenticity")
    assert passes_calibration_gate(legacy_big) == (True, ())
    assert passes_calibration_gate(replace(legacy_big, ece=0.5))[0] is False


def test_sizing_unlock_by_mode_and_exit_lock():
    now = GENERATED + timedelta(days=1)
    paper_70 = _report(70)
    mid = 1.0 + 1.0 * (0.80 - DECISION_MIN_PROB)
    unlocked = compute_entry_size_multiplier(
        rubric_id="catalyst_direction",
        model_id=MODEL,
        p_best=0.80,
        calibration_report=paper_70,
        now=now,
        mode="paper_tournament",
    )
    assert unlocked == pytest.approx(mid)
    locked_live = compute_entry_size_multiplier(
        rubric_id="catalyst_direction",
        model_id=MODEL,
        p_best=0.80,
        calibration_report=paper_70,
        now=now,
        mode="live",
    )
    assert locked_live == 1.0
    # Exits are unconditionally 1.0x in every mode.
    assert compute_entry_size_multiplier(
        rubric_id="catalyst_direction",
        model_id=MODEL,
        p_best=0.99,
        calibration_report=paper_70,
        now=now,
        is_exit=True,
        mode="paper_tournament",
    ) == 1.0
    # Legacy default (no mode) still requires n>=200.
    assert compute_entry_size_multiplier(
        rubric_id="catalyst_direction",
        model_id=MODEL,
        p_best=0.80,
        calibration_report=paper_70,
        now=now,
    ) == 1.0
    # Bounds clip at 1.5 / 0.5 under the offensive gate too.
    hot = _report(100, kappa=10.0)
    assert compute_entry_size_multiplier(
        rubric_id="catalyst_direction",
        model_id=MODEL,
        p_best=1.0,
        calibration_report=hot,
        now=now,
        mode="paper_tournament",
    ) == 1.5
