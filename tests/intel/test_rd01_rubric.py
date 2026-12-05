"""SPEC-W3-11 / RD-01: rubric coverage, scored sample, and agreement math.

The suite is offline and deterministic.  It reconstructs every checked-in
``IntelEvent``, replays ``apply_filter`` in point-in-time order with all earlier
corpus events as ``known_events``, and recomputes the confusion matrix, raw
agreement, Cohen's kappa, the complete disagreement set, and every
criterion-level rubric value (tier, precision, horizon, novelty, and
corroboration).  Nothing is hand-estimated: the tests fail if the fixture, the
filter output, or the research artifact drift.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import pytest

from src.intel import filter as intel_filter
from src.intel.filter import (
    FILTER_VERSION,
    PRIMARY_SOURCE_DOMAINS,
    SOURCE_TIERS,
    apply_filter,
)
from src.intel.models import (
    VALID_INTEL_SOURCES,
    IntelEvent,
    compute_content_hash,
    compute_event_id,
)
from src.intel.ontology import DEFAULT_ONTOLOGY

ROOT = Path(__file__).resolve().parents[2]
CORPUS_PATH = ROOT / "tests" / "intel" / "fixtures" / "rd01_sample_corpus.json"
REPORT_PATH = ROOT / "artifacts" / "research" / "RD-01-news-quality.md"

REQUIRED_EVENT_FIELDS = {
    "event_id",
    "source",
    "source_version",
    "event_time",
    "available_at",
    "retrieved_at",
    "entity_ids",
    "title",
    "body",
    "url",
    "revision_id",
    "raw",
    "content_hash",
    "human_label",
    "human_rationale",
    "rubric_scores",
}

RUBRIC_KEYS = {
    "source_tier",
    "entity_precision",
    "novelty",
    "causal_horizon",
    "corroboration_count",
}

ALLOWED_HORIZONS = {
    "INTRADAY",
    "DAYS_1_5",
    "WEEKS_1_4",
    "MONTHS_1_12",
    "STRUCTURAL",
    "UNCLASSIFIED",
}

GATE_REASONS_REQUIRED = {
    "gate1_unknown_entity",
    "gate1_missing_entity",
    "gate1_entity_ambiguous",
    "gate1_no_canonical_entity",
    "gate1_entity_mismatch",
    "gate2_banned_tier3",
    "gate2_unknown_domain",
    "gate3_duplicate",
    "gate3_stale",
    "gate4_unclassified",
}

VERIFIED_DOIS_AND_URLS = (
    "10.1257/aer.20191823",
    "10.1093/qje/qjw024",
    "https://data.gdeltproject.org/documentation/ISA.2013.GDELT.pdf",
    "10.1111/j.1540-6261.2007.01232.x",
    "10.1093/rfs/hhq141",
    "10.1111/j.1540-6261.2010.01625.x",
    "https://papers.ssrn.com/sol3/papers.cfm?abstract_id=1126816",
    "https://academic.oup.com/rfs/article-abstract/14/1/79/1587398",
    "10.1177/001316446002000104",
    "10.2307/2529310",
    "https://www.spglobal.com/spdji/en/documents/methodologies/methodology-sp-500-rvnpck-ai-sentiment-indices.pdf",
    "https://www.wiley.com/en-us/Trading+on+Sentiment%3A+The+Power+of+Minds+Over+Markets-p-9781119122760",
    "978-1-119-12276-0",
    "978-1-119-16375-6",
)


def _load_corpus() -> dict:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def corpus() -> dict:
    return _load_corpus()


def _as_of(corpus: dict) -> datetime:
    value = datetime.fromisoformat(corpus["as_of"])
    assert value.tzinfo is not None
    assert value.utcoffset() == timezone.utc.utcoffset(value)
    return value


def _build_event(item: dict) -> IntelEvent:
    """Construct the event exactly as the fixture records it."""

    event = IntelEvent(
        event_id=item["event_id"],
        source=item["source"],
        source_version=item["source_version"],
        event_time=datetime.fromisoformat(item["event_time"]),
        available_at=datetime.fromisoformat(item["available_at"]),
        retrieved_at=datetime.fromisoformat(item["retrieved_at"]),
        entity_ids=tuple(item["entity_ids"]),
        title=item["title"],
        body=item["body"],
        url=item["url"],
        content_hash=item["content_hash"],
        revision_id=item["revision_id"],
        raw=item["raw"],
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
    )
    override = item.get("defensive_override")
    if override:
        # Deliberate test seam for the filter's defensive missing-entity branch;
        # IntelEvent itself refuses to construct an empty non-macro event.
        assert set(override) == {"entity_ids"}
        object.__setattr__(event, "entity_ids", tuple(override["entity_ids"]))
    return event


def _pit_order(corpus: dict) -> list[dict]:
    # Stable PIT order; event_id breaks ties deterministically.
    return sorted(
        corpus["events"],
        key=lambda item: (item["available_at"], item["event_id"]),
    )


def _replay(corpus: dict) -> tuple[dict[str, object], list[dict]]:
    """Replay the corpus and return verdicts plus the PIT-ordered items."""

    as_of = _as_of(corpus)
    ordered = _pit_order(corpus)
    known: list[IntelEvent] = []
    verdicts: dict[str, object] = {}
    for item in ordered:
        event = _build_event(item)
        verdict = apply_filter(event, as_of=as_of, known_events=tuple(known))
        verdicts[item["event_id"]] = verdict
        known.append(event)
    return verdicts, ordered


def _confusion(corpus: dict, verdicts: dict[str, object]) -> dict[str, int]:
    tp = fp = fn = tn = 0
    for item in corpus["events"]:
        human_pass = item["human_label"] == "pass"
        filter_pass = verdicts[item["event_id"]].passed
        if human_pass and filter_pass:
            tp += 1
        elif not human_pass and filter_pass:
            fp += 1
        elif human_pass and not filter_pass:
            fn += 1
        else:
            tn += 1
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn}


def _agreement(confusion: dict[str, int]) -> tuple[float, float]:
    tp, fp, fn, tn = (confusion[k] for k in ("tp", "fp", "fn", "tn"))
    n = tp + fp + fn + tn
    p_o = (tp + tn) / n
    p_e = ((tp + fp) * (tp + fn) + (fn + tn) * (fp + tn)) / (n * n)
    kappa = (p_o - p_e) / (1.0 - p_e)
    return p_o, kappa


def _disagreements(corpus: dict, verdicts: dict[str, object]) -> list[dict]:
    found = []
    for item in corpus["events"]:
        verdict = verdicts[item["event_id"]]
        filter_label = "pass" if verdict.passed else "reject"
        if filter_label == item["human_label"]:
            continue
        found.append(
            {
                "event_id": item["event_id"],
                "human_label": item["human_label"],
                "filter_label": filter_label,
                "filter_reason": (
                    "passed_all_gates"
                    if verdict.passed
                    else verdict.gate_results[-1].reason
                ),
                "explanation": item["human_rationale"],
            }
        )
    return sorted(found, key=lambda row: row["event_id"])


def _expected_tier(item: dict) -> int:
    """Gate 2's deterministic tier for the event's URL or primary source."""

    if item["url"] is None:
        host = PRIMARY_SOURCE_DOMAINS.get(item["source"])
    else:
        parsed = urlparse(item["url"])
        host = parsed.hostname.lower().rstrip(".") if parsed.hostname else None
    if not host:
        return 0
    for tier in (1, 2, 3):
        for domain in SOURCE_TIERS[tier]:
            if host == domain or host.endswith("." + domain):
                return tier
    return 0


def _expected_precision(verdict: object) -> float:
    """Gate 1's precision; 0.0 when Gate 1 rejects (no resolved entity)."""

    gate1 = verdict.gate_results[0]
    assert gate1.gate == 1
    if gate1.passed:
        return float(gate1.detail["entity_precision"])
    return 0.0


def _expected_horizon(item: dict) -> str:
    """The Gate 4 rule's tag, or UNCLASSIFIED when no deterministic cue exists."""

    return intel_filter._horizon_for_event(_build_event(item)) or "UNCLASSIFIED"


# ---------------------------------------------------------------------------
# Fixture schema and provenance
# ---------------------------------------------------------------------------


def test_corpus_exists_loads_and_has_non_licensed_provenance(corpus: dict) -> None:
    assert CORPUS_PATH.is_file()
    assert corpus["schema_version"] == "1.0.0"
    assert corpus["filter_version"] == FILTER_VERSION == "4g-v1"
    assert corpus["ontology_version"] == DEFAULT_ONTOLOGY.ontology_version == "1.0.0"

    provenance = corpus["provenance"]
    assert provenance["classification"] == "non_licensed_synthetic_public_fact"
    assert provenance["created"] == "2026-12-05"
    assert provenance["copyrighted_wire_text"] is False
    statement = provenance["statement"].lower()
    assert "synthetic" in statement or "public-fact" in statement
    assert "zero copyrighted wire text" in statement

    as_of = _as_of(corpus)
    assert as_of.year == 2026 and as_of.month == 11 and as_of.day == 15


def test_corpus_has_100_plus_unique_events_and_all_required_fields(corpus: dict) -> None:
    events = corpus["events"]
    assert len(events) >= 100
    assert len(events) == len({item["event_id"] for item in events})
    assert len(events) == 120  # deliberate, pinned sample size

    for item in events:
        assert REQUIRED_EVENT_FIELDS <= set(item), item["event_id"]
        assert item["source"] in VALID_INTEL_SOURCES
        assert item["human_label"] in {"pass", "reject"}
        assert isinstance(item["human_rationale"], str) and item["human_rationale"].strip()
        assert isinstance(item["raw"], dict)
        assert "natural_key" in item["raw"]
        available = datetime.fromisoformat(item["available_at"])
        event_time = datetime.fromisoformat(item["event_time"])
        assert available >= event_time
        assert available <= _as_of(corpus)
        assert item["url"] is None or isinstance(item["url"], str)


def test_every_rubric_score_is_present_and_valid(corpus: dict) -> None:
    for item in corpus["events"]:
        scores = item["rubric_scores"]
        assert set(scores) == RUBRIC_KEYS, item["event_id"]
        assert scores["source_tier"] in {0, 1, 2, 3}
        assert isinstance(scores["source_tier"], int)
        assert scores["entity_precision"] in {0.0, 0.7, 0.9, 1.0}
        assert isinstance(scores["entity_precision"], float)
        assert isinstance(scores["novelty"], float)
        assert 0.0 <= scores["novelty"] <= 1.0
        assert scores["causal_horizon"] in ALLOWED_HORIZONS
        corroboration = scores["corroboration_count"]
        assert isinstance(corroboration, int) and not isinstance(corroboration, bool)
        assert corroboration >= 0

    all_scores = [item["rubric_scores"] for item in corpus["events"]]
    assert any(row["corroboration_count"] == 0 for row in all_scores)
    assert any(row["corroboration_count"] >= 2 for row in all_scores)
    assert {row["causal_horizon"] for row in all_scores} == ALLOWED_HORIZONS


def test_every_criterion_score_matches_the_deterministic_filter(corpus: dict) -> None:
    verdicts, _ = _replay(corpus)
    tier_mismatch: list[tuple[str, int, int]] = []
    precision_mismatch: list[tuple[str, float, float]] = []
    horizon_mismatch: list[tuple[str, str, str]] = []

    for item in corpus["events"]:
        verdict = verdicts[item["event_id"]]
        scores = item["rubric_scores"]

        expected_tier = _expected_tier(item)
        if scores["source_tier"] != expected_tier:
            tier_mismatch.append(
                (item["event_id"], scores["source_tier"], expected_tier)
            )

        expected_precision = _expected_precision(verdict)
        if scores["entity_precision"] != expected_precision:
            precision_mismatch.append(
                (item["event_id"], scores["entity_precision"], expected_precision)
            )

        expected_horizon = _expected_horizon(item)
        if scores["causal_horizon"] != expected_horizon:
            horizon_mismatch.append(
                (item["event_id"], scores["causal_horizon"], expected_horizon)
            )
        if verdict.passed:
            assert scores["causal_horizon"] == verdict.causal_horizon

    assert tier_mismatch == []
    assert precision_mismatch == []
    assert horizon_mismatch == []

    pinned = corpus["pinned_metrics"]["criterion_agreement"]
    assert pinned["source_tier"] == {"matched": 120, "diverged": 0}
    assert pinned["entity_precision"] == {"matched": 120, "diverged": 0}
    assert pinned["causal_horizon"] == {"matched": 120, "diverged": 0}

    assert set(SOURCE_TIERS) == {1, 2, 3}
    assert Counter(item["rubric_scores"]["source_tier"] for item in corpus["events"]) == {
        0: 3,
        1: 97,
        2: 13,
        3: 7,
    }
    assert Counter(
        item["rubric_scores"]["entity_precision"] for item in corpus["events"]
    ) == {0.0: 8, 0.9: 1, 1.0: 111}
    assert Counter(
        item["rubric_scores"]["causal_horizon"] for item in corpus["events"]
    ) == {
        "INTRADAY": 34,
        "DAYS_1_5": 29,
        "WEEKS_1_4": 27,
        "MONTHS_1_12": 15,
        "STRUCTURAL": 9,
        "UNCLASSIFIED": 6,
    }


def test_material_novelty_divergences_are_exactly_the_two_disclosed_rows(
    corpus: dict,
) -> None:
    verdicts, _ = _replay(corpus)
    by_id = {item["event_id"]: item for item in corpus["events"]}
    scored: list[dict] = []
    material: list[str] = []

    for item in corpus["events"]:
        verdict = verdicts[item["event_id"]]
        if not any(gate.gate == 3 for gate in verdict.gate_results):
            continue
        scored.append(item)
        if abs(item["rubric_scores"]["novelty"] - verdict.novelty) > 0.01:
            material.append(item["event_id"])

    pinned = corpus["pinned_metrics"]["criterion_agreement"]["novelty"]
    assert len(scored) == pinned["scored_rows"] == 102
    assert sorted(material) == pinned["diverged_event_ids"] == [
        "a1ec55505b739f1ec02f56d9838bef4502d5ecd9e013043b2295d1eeaf784531",
        "f9f079bdf195c48eff7571d109775907d782af0610f41d80adfb8781ccd9be75",
    ]
    assert len(scored) - len(material) == pinned["matched_within_0_01"] == 100
    assert len(material) == pinned["diverged_materially"] == 2

    for event_id in material:
        item = by_id[event_id]
        verdict = verdicts[event_id]
        assert (item["human_label"] == "pass") != verdict.passed

    for item in scored:
        if item["event_id"] in material:
            continue
        verdict = verdicts[item["event_id"]]
        assert abs(item["rubric_scores"]["novelty"] - verdict.novelty) <= 0.01


def test_corroboration_counts_follow_the_documented_source_rule(corpus: dict) -> None:
    counts = Counter(
        item["rubric_scores"]["corroboration_count"] for item in corpus["events"]
    )
    assert counts == {0: 109, 1: 3, 2: 8}
    assert corpus["pinned_metrics"]["corroboration_distribution"] == {
        "0": 109,
        "1": 3,
        "2": 8,
    }

    by_prefix = {item["event_id"][:8]: item for item in corpus["events"]}
    assert by_prefix["b239fa73"]["rubric_scores"]["corroboration_count"] == 0
    assert "zero independent corroboration" in by_prefix["b239fa73"][
        "human_rationale"
    ].lower()

    for item in corpus["events"]:
        count = item["rubric_scores"]["corroboration_count"]
        rationale = item["human_rationale"].lower()
        if item["source"] != "gdelt":
            assert count == 0, item["event_id"]
        if count == 2:
            assert "multi-outlet" in rationale, item["event_id"]
        if count == 1:
            assert "independent" in rationale, item["event_id"]
        if "zero independent corroboration" in rationale:
            assert count == 0, item["event_id"]


def test_event_ids_and_content_hashes_are_recomputable(corpus: dict) -> None:
    for item in corpus["events"]:
        assert item["content_hash"] == compute_content_hash(item["raw"])
        assert item["event_id"] == compute_event_id(
            item["source"],
            item["raw"]["natural_key"],
            datetime.fromisoformat(item["available_at"]),
        )
        event = _build_event(item)
        assert event.ontology_version == corpus["ontology_version"]
        assert event.filter_version == corpus["filter_version"]


def test_defensive_missing_entity_seam_is_explicit(corpus: dict) -> None:
    overridden = [item for item in corpus["events"] if "defensive_override" in item]
    assert len(overridden) == 1
    item = overridden[0]
    assert item["source"] == "sec_8k"
    assert item["defensive_override"] == {"entity_ids": []}
    assert item["entity_ids"], "construction needs a valid placeholder entity"

    # Without the seam the event is valid; with it, Gate 1 must fail closed.
    base = {key: value for key, value in item.items() if key != "defensive_override"}
    plain = _build_event(base)
    assert apply_filter(plain, as_of=_as_of(corpus)).passed is True
    verdict = apply_filter(_build_event(item), as_of=_as_of(corpus))
    assert verdict.passed is False
    assert verdict.gate_results[-1].reason == "gate1_missing_entity"


def test_known_event_ids_are_pit_safe(corpus: dict) -> None:
    ordered = _pit_order(corpus)
    rank = {item["event_id"]: index for index, item in enumerate(ordered)}
    by_id = {item["event_id"]: item for item in corpus["events"]}
    as_of = _as_of(corpus)

    for item in corpus["events"]:
        for target_id in item.get("known_event_ids", []):
            assert target_id in by_id
            target = by_id[target_id]
            assert rank[target_id] < rank[item["event_id"]]
            assert datetime.fromisoformat(target["available_at"]) <= as_of
            assert datetime.fromisoformat(target["available_at"]) <= datetime.fromisoformat(
                item["available_at"]
            )


# ---------------------------------------------------------------------------
# Recomputed agreement math
# ---------------------------------------------------------------------------


def test_recomputed_confusion_and_agreement_match_pinned_metrics(corpus: dict) -> None:
    verdicts, _ = _replay(corpus)
    confusion = _confusion(corpus, verdicts)
    p_o, kappa = _agreement(confusion)

    pinned = corpus["pinned_metrics"]
    assert {
        "n_events",
        "raw_agreement_pct",
        "cohens_kappa",
        "confusion_matrix",
        "disagreements",
    } <= set(pinned)
    assert set(pinned["confusion_matrix"]) == {"tp", "fp", "fn", "tn"}
    assert pinned["n_events"] == len(corpus["events"]) == 120
    assert pinned["confusion_matrix"] == confusion
    assert pinned["confusion_matrix"] == {"tp": 88, "fp": 2, "fn": 6, "tn": 24}
    assert pinned["raw_agreement_pct"] == round(p_o * 100.0, 4) == 93.3333
    assert pinned["cohens_kappa"] == round(kappa, 6) == 0.813953
    assert p_o == pytest.approx(112 / 120)
    assert kappa == pytest.approx((112 / 120 - 9240 / 14400) / (1 - 9240 / 14400))


def test_recomputed_disagreements_match_pinned_metrics_exactly(corpus: dict) -> None:
    verdicts, _ = _replay(corpus)
    pinned = corpus["pinned_metrics"]["disagreements"]
    recomputed = _disagreements(corpus, verdicts)

    assert pinned == recomputed
    for row in pinned:
        assert set(row) == {
            "event_id",
            "human_label",
            "filter_label",
            "filter_reason",
            "explanation",
        }
    assert 6 <= len(pinned) <= 10
    assert len(pinned) == 8
    assert {row["human_label"] for row in pinned} == {"pass", "reject"}
    assert {row["filter_label"] for row in pinned} == {"pass", "reject"}
    assert {row["filter_reason"] for row in pinned} >= {
        "gate1_entity_ambiguous",
        "gate1_no_canonical_entity",
        "gate2_unknown_domain",
        "gate3_duplicate",
        "gate3_stale",
        "gate4_unclassified",
        "passed_all_gates",
    }
    assert all(row["explanation"].strip() for row in pinned)


# ---------------------------------------------------------------------------
# Corpus coverage: gates, reasons, sources, horizons
# ---------------------------------------------------------------------------


def test_corpus_exercises_all_gates_both_directions(corpus: dict) -> None:
    verdicts, _ = _replay(corpus)
    failed = [v for v in verdicts.values() if not v.passed]
    reasons = {v.gate_results[-1].reason for v in failed}
    assert GATE_REASONS_REQUIRED <= reasons

    expected_gate_counts = {
        1: (120, 112, 8),
        2: (112, 102, 10),
        3: (102, 93, 9),
        4: (93, 90, 3),
    }
    for gate_number, (attempted, passed, rejected) in expected_gate_counts.items():
        attempted_verdicts = [
            v
            for v in verdicts.values()
            if any(gate.gate == gate_number for gate in v.gate_results)
        ]
        gate_passes = [
            v
            for v in attempted_verdicts
            if next(g for g in v.gate_results if g.gate == gate_number).passed
        ]
        assert len(attempted_verdicts) == attempted
        assert len(gate_passes) == passed
        assert len(attempted_verdicts) - len(gate_passes) == rejected

    for gate_number in (1, 2, 3, 4):
        assert any(
            any(gate.gate == gate_number and gate.passed for gate in v.gate_results)
            for v in verdicts.values()
        ), f"Gate {gate_number} has no pass case"
        assert any(
            v.gate_results[-1].gate == gate_number for v in failed
        ), f"Gate {gate_number} has no rejection case"

    # Every tier-3 domain named by the spec is exercised as a Gate 2 rejection.
    rejected_urls = " ".join(
        (item["url"] or "") for item in corpus["events"] if not verdicts[item["event_id"]].passed
    )
    for domain in (
        "fool.com",
        "seekingalpha.com",
        "zacks.com",
        "benzinga.com",
    ):
        assert domain in rejected_urls, domain

    # Stale events are really past the 16.2-day cutoff.
    as_of = _as_of(corpus)
    stale = [
        item
        for item in corpus["events"]
        if not verdicts[item["event_id"]].passed
        and verdicts[item["event_id"]].gate_results[-1].reason == "gate3_stale"
    ]
    assert stale
    for item in stale:
        age_days = (
            as_of - datetime.fromisoformat(item["event_time"])
        ).total_seconds() / 86400.0
        assert age_days > 16.2

    # Duplicate fixtures are genuine exact or normalized matches of earlier rows.
    duplicates = [
        item
        for item in corpus["events"]
        if not verdicts[item["event_id"]].passed
        and verdicts[item["event_id"]].gate_results[-1].reason == "gate3_duplicate"
    ]
    assert duplicates
    exact_hash_dupes = 0
    normalized_title_dupes = 0
    by_id = {item["event_id"]: item for item in corpus["events"]}

    def normalize_title(title: str) -> str:
        return " ".join(
            "".join(ch.lower() if ch.isalnum() else " " for ch in title).split()
        )

    for item in duplicates:
        earlier = [
            by_id[target_id]
            for target_id in item.get("known_event_ids", [])
            if target_id in by_id
        ]
        assert earlier, item["event_id"]
        if any(other["content_hash"] == item["content_hash"] for other in earlier):
            exact_hash_dupes += 1
        if any(
            normalize_title(other["title"]) == normalize_title(item["title"])
            and tuple(sorted(other["entity_ids"])) == tuple(sorted(item["entity_ids"]))
            for other in earlier
        ):
            normalized_title_dupes += 1
    assert exact_hash_dupes >= 1
    assert normalized_title_dupes >= 1


def test_corpus_covers_all_valid_sources_and_horizons(corpus: dict) -> None:
    sources = {item["source"] for item in corpus["events"]}
    assert sources == set(VALID_INTEL_SOURCES)
    assert sources == {
        "sec_8k",
        "sec_form4",
        "fred",
        "gpr",
        "gdelt",
        "polymarket",
        "kalshi",
    }

    expected_counts = {
        "sec_8k": 50,
        "sec_form4": 9,
        "fred": 12,
        "gpr": 7,
        "gdelt": 27,
        "polymarket": 7,
        "kalshi": 8,
    }
    assert Counter(item["source"] for item in corpus["events"]) == expected_counts
    for source, total in expected_counts.items():
        rows = [item for item in corpus["events"] if item["source"] == source]
        assert len(rows) == total
        assert sum(item["human_label"] == "pass" for item in rows) + sum(
            item["human_label"] == "reject" for item in rows
        ) == total

    verdicts, _ = _replay(corpus)
    passed_horizons = {
        v.causal_horizon for v in verdicts.values() if v.passed
    }
    assert passed_horizons == {
        "INTRADAY",
        "DAYS_1_5",
        "WEEKS_1_4",
        "MONTHS_1_12",
        "STRUCTURAL",
    }
    assert Counter(
        v.causal_horizon for v in verdicts.values() if v.passed
    ) == {
        "INTRADAY": 28,
        "DAYS_1_5": 19,
        "WEEKS_1_4": 24,
        "MONTHS_1_12": 12,
        "STRUCTURAL": 7,
    }
    rubric_horizons = {
        item["rubric_scores"]["causal_horizon"] for item in corpus["events"]
    }
    assert rubric_horizons == ALLOWED_HORIZONS
    assert Counter(
        item["rubric_scores"]["causal_horizon"] for item in corpus["events"]
    ) == {
        "INTRADAY": 34,
        "DAYS_1_5": 29,
        "WEEKS_1_4": 27,
        "MONTHS_1_12": 15,
        "STRUCTURAL": 9,
        "UNCLASSIFIED": 6,
    }

    # Every gate reason in the corpus is a real filter reason.
    reason_counts = Counter(
        v.gate_results[-1].reason for v in verdicts.values() if not v.passed
    )
    assert reason_counts["gate1_missing_entity"] == 1
    assert reason_counts["gate1_entity_ambiguous"] == 1
    assert reason_counts["gate1_no_canonical_entity"] == 2
    assert reason_counts["gate1_entity_mismatch"] == 2
    assert reason_counts["gate2_banned_tier3"] == 7
    assert reason_counts["gate2_unknown_domain"] == 3
    assert reason_counts["gate3_duplicate"] == 6
    assert reason_counts["gate3_stale"] == 3
    assert reason_counts["gate4_unclassified"] == 3


# ---------------------------------------------------------------------------
# Research artifact
# ---------------------------------------------------------------------------


def test_report_exists_and_documents_the_rubric() -> None:
    assert REPORT_PATH.is_file()
    report = REPORT_PATH.read_text(encoding="utf-8")
    assert len(report) > 10_000

    lowered = report.lower()
    for gate in ("Gate 1", "Gate 2", "Gate 3", "Gate 4"):
        assert gate in report
    assert "corroboration count" in lowered
    assert "confidence = tier_weight * entity_precision * novelty * horizon_weight" in report
    assert "tau = config.NEWS_TAU_DAYS = 7.0" in report or "7.0" in report
    assert "0.10" in report
    assert "16.2" in report
    assert "4.85" in report
    assert "time constant" in lowered
    assert "7-day half-life" not in lowered
    assert "criterion-level divergences" in lowered
    assert "zero criterion-level divergences" in lowered

    for token in ("ADOPT", "ADJUST", "REJECT", "What would change the conclusion"):
        assert token in report
    assert "falsif" in lowered

    for criterion in (
        "Source Tier",
        "Entity Precision",
        "Novelty",
        "Causal Horizon",
        "Corroboration Count",
    ):
        assert criterion in report


def test_report_pins_exact_metrics_and_disagreement_ids(corpus: dict) -> None:
    report = REPORT_PATH.read_text(encoding="utf-8")
    pinned = corpus["pinned_metrics"]

    assert f"{pinned['raw_agreement_pct']:.4f}%" in report
    assert f"{pinned['cohens_kappa']:.6f}" in report
    for key in ("tp", "fp", "fn", "tn"):
        assert f"{key} = {pinned['confusion_matrix'][key]}" in report
    assert "tp = 88" in report
    assert "fp = 2" in report
    assert "fn = 6" in report
    assert "tn = 24" in report
    assert "93.3333%" in report
    assert "0.813953" in report
    assert "112/120" in report
    assert "9240/14400" in report

    for row in pinned["disagreements"]:
        assert row["event_id"] in report, row["event_id"]
        assert row["filter_reason"] in report, row["filter_reason"]


def test_report_tables_match_recomputed_corpus_counts(corpus: dict) -> None:
    report = REPORT_PATH.read_text(encoding="utf-8")
    verdicts, _ = _replay(corpus)

    # Source table.
    for source in (
        "sec_8k",
        "sec_form4",
        "fred",
        "gpr",
        "gdelt",
        "polymarket",
        "kalshi",
    ):
        rows = [item for item in corpus["events"] if item["source"] == source]
        human_pass = sum(item["human_label"] == "pass" for item in rows)
        filter_pass = sum(verdicts[item["event_id"]].passed for item in rows)
        line = (
            f"| `{source}` | {len(rows)} | {human_pass} | "
            f"{len(rows) - human_pass} | {filter_pass} | {len(rows) - filter_pass} |"
        )
        assert line in report, line
    assert "| **Total** | **120** | **94** | **26** | **90** | **30** |" in report

    # Gate table.
    labels = {1: "Entity", 2: "Source", 3: "Novelty", 4: "Horizon"}
    for gate_number, label in labels.items():
        attempted = [
            v
            for v in verdicts.values()
            if any(gate.gate == gate_number for gate in v.gate_results)
        ]
        gate_passes = [
            v
            for v in attempted
            if next(
                gate for gate in v.gate_results if gate.gate == gate_number
            ).passed
        ]
        line = (
            f"| {gate_number} {label} | {len(attempted)} | {len(gate_passes)} | "
            f"{len(attempted) - len(gate_passes)} |"
        )
        assert line in report, line
    passed_total = sum(verdict.passed for verdict in verdicts.values())
    assert (
        f"| **Final** | **120** | **{passed_total}** | "
        f"**{len(verdicts) - passed_total}** | — |"
    ) in report

    # Exact gate-reason counts.
    reason_counts = Counter(
        verdict.gate_results[-1].reason
        for verdict in verdicts.values()
        if not verdict.passed
    )
    for reason, count in reason_counts.items():
        assert f"`{reason}` {count}" in report, reason

    # Horizon counts, passed and all-row rubric.
    assert "`INTRADAY` 28, `DAYS_1_5` 19, `WEEKS_1_4` 24, `MONTHS_1_12` 12," in report
    assert "`STRUCTURAL` 7." in report
    assert "`INTRADAY` 34, `DAYS_1_5` 29, `WEEKS_1_4` 27, `MONTHS_1_12` 15, `STRUCTURAL` 9," in report
    assert "`UNCLASSIFIED` 6." in report

    # The pinned disagreement count is stated in the artifact.
    assert "eight disagreements" in report


def test_report_documents_criterion_alignment_and_corroboration() -> None:
    report = REPORT_PATH.read_text(encoding="utf-8")
    lowered = report.lower()

    assert "zero criterion-level divergences" in lowered
    for token in (
        "`source_tier`",
        "`entity_precision`",
        "`causal_horizon`",
        "`corroboration_count`",
    ):
        assert token in report, token

    for row in (
        "| `source_tier` | 120 | 0 |",
        "| `entity_precision` | 120 | 0 |",
        "| `causal_horizon` | 120 | 0 |",
        "| 0 | 109 |",
        "| 1 | 3 |",
        "| 2 | 8 |",
    ):
        assert row in report, row
    assert "100 of 102" in report
    assert "two disclosed novelty" in lowered or "two material novelty" in lowered


def test_report_cites_only_the_verified_dated_sources() -> None:
    report = REPORT_PATH.read_text(encoding="utf-8")
    assert "2026-12-05" in report
    for token in VERIFIED_DOIS_AND_URLS:
        assert token in report, token

    # Dated bibliographic anchors from the verified list.
    for token in (
        "Caldara",
        "Iacoviello",
        "2022",
        "American Economic Review",
        "Baker",
        "Bloom",
        "Davis",
        "2016",
        "Quarterly Journal of Economics",
        "Leetaru",
        "Schrodt",
        "2013",
        "Tetlock",
        "2007",
        "2011",
        "Journal of Finance",
        "Loughran",
        "McDonald",
        "2011",
        "Lerman",
        "Livnat",
        "2010",
        "Lakonishok",
        "Lee",
        "2001",
        "Cohen",
        "1960",
        "Landis",
        "Koch",
        "1977",
        "RavenPack",
        "relevance",
        "novelty",
        "sentiment",
        "Peterson",
        "Trading on Sentiment",
        "Wiley",
        "LSEG",
        "MarketPsych",
        "Thomson Reuters MarketPsych Indices",
    ):
        assert token in report, token

    # The unverified LSEG PDF citation and its unconfirmed day-of-month date
    # must be gone completely.
    assert "lseg.com/content/dam" not in report
    assert "nlp-in-financial-services" not in report
    assert "2021, July 22" not in report

    # The artifact must state its own limitations honestly.
    lowered = report.lower()
    for phrase in (
        "synthetic",
        "single-annotator",
        "no live alpha",
        "not a self-certification",
    ):
        assert phrase in lowered
    assert "120" in report
