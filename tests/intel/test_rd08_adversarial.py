"""SPEC-W3-12 / RD-08: adversarial fixtures, leakage proof, and exit invariants.

Offline and deterministic. Rebuilds the checked-in adversarial corpus,
replays every adversarial class against the production modules, and
recomputes entity-disambiguation precision/recall/F1 plus the Wave 3
exit-criteria invariants. No network access anywhere.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.intel.eval_rd08 import (
    EVAL_RD08_VERSION,
    evaluate_rd08,
)
from src.intel.filter import FILTER_VERSION, apply_filter
from src.intel.models import (
    IntelEvent,
    IntelValidationError,
    compute_content_hash,
    compute_event_id,
)
from src.intel.ontology import (
    DEFAULT_ONTOLOGY,
    AmbiguousEntity,
    NoCanonicalEntity,
    OntologyError,
)

ROOT = Path(__file__).resolve().parents[2]
CORPUS_PATH = ROOT / "tests" / "intel" / "fixtures" / "rd08_adversarial_corpus.json"
EVAL_PATH = ROOT / "src" / "intel" / "eval_rd08.py"
REPORT_PATH = ROOT / "artifacts" / "research" / "RD-08-adversarial.md"

REQUIRED_CLASSES = {
    "psq_vs_psqh",
    "fred_same_day_revisions",
    "sec_acceptance_vs_filing",
    "republished_wire_duplicate",
    "tier3_clickbait",
    "ambiguous_tickers",
    "macro_retroactive_revision",
    "future_dated_event",
}

FORBIDDEN_IMPORT_ROOTS = {
    "httpx",
    "requests",
    "openai",
    "anthropic",
    "alpaca",
    "urllib",
    "socket",
    "aiohttp",
}


def _load_corpus() -> dict:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def corpus() -> dict:
    return _load_corpus()


@pytest.fixture(scope="module")
def report_dict() -> dict:
    return evaluate_rd08().to_dict()


def _dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    return parsed.astimezone(timezone.utc)


def test_corpus_schema_and_provenance(corpus: dict) -> None:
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


def test_corpus_covers_all_8_adversarial_classes(corpus: dict) -> None:
    assert set(corpus["fixture_classes"]) == REQUIRED_CLASSES
    classes = corpus["fixture_classes"]
    assert len(classes["psq_vs_psqh"]["headlines"]) >= 6
    assert len(classes["tier3_clickbait"]["cases"]) >= 8
    assert len(classes["ambiguous_tickers"]["unpinned"]) >= 6
    assert len(classes["ambiguous_tickers"]["disambiguated"]) >= 6
    assert {"subcase_a", "subcase_b"} <= set(
        classes["future_dated_event"]
    )


def test_entity_disambiguation_cases_cover_required_categories(
    corpus: dict,
) -> None:
    cases = corpus["entity_disambiguation_cases"]
    assert len(cases) >= 30
    assert len(cases) == 40
    assert len({item["id"] for item in cases}) == 40
    categories = {item["category"] for item in cases}
    assert {
        "unambiguous_positive",
        "disambiguated_positive",
        "unpinned_ambiguous",
        "psq_psqh_collision",
        "unknown_issuer",
    } <= categories
    positives = [c for c in cases if c["expected_entity_id"] is not None]
    negatives = [c for c in cases if c["expected_entity_id"] is None]
    assert len(positives) == 21
    assert len(negatives) == 19


# ---------------------------------------------------------------------------
# One dedicated test per adversarial class
# ---------------------------------------------------------------------------


def test_class_psq_vs_psqh_never_collide(corpus: dict) -> None:
    headlines = corpus["fixture_classes"]["psq_vs_psqh"]["headlines"]
    assert len(headlines) >= 6
    for item in headlines:
        if item["expected_outcome"] == "resolve":
            resolved = DEFAULT_ONTOLOGY.resolve(item["text"])
            assert [e.entity_id for e in resolved] == [
                item["expected_entity_id"]
            ], item["id"]
        else:
            with pytest.raises((AmbiguousEntity, NoCanonicalEntity, OntologyError)):
                DEFAULT_ONTOLOGY.resolve(item["text"])
    psq = DEFAULT_ONTOLOGY.resolve_exact("PSQ")
    psqh = DEFAULT_ONTOLOGY.resolve_exact("PSQH")
    assert psq.entity_id == "etf:US:PSQ"
    assert psqh.entity_id == "equity:US:PSQH"
    assert psq.cik == "0001174610"
    assert psqh.cik == "0001847064"
    assert psq.legal_name != psqh.legal_name


def test_class_fred_same_day_revisions_retain_both_vintages(
    corpus: dict, tmp_path: Path
) -> None:
    from src.data import PointInTimeFeatureStore, PointInTimeRecord
    from src.intel.features import derive_macro_features

    spec = corpus["fixture_classes"]["fred_same_day_revisions"]
    pit = PointInTimeFeatureStore(storage_path=str(tmp_path / "fred"))
    event_time = _dt(spec["event_time"])
    pit.upsert_records(
        [
            PointInTimeRecord(
                event_time=event_time,
                available_at=_dt(spec["rev1"]["available_at"]),
                source="fred",
                entity_id=spec["entity_id"],
                field=spec["field"],
                value=spec["rev1"]["value"],
                revision_id=spec["rev1"]["revision_id"],
            )
        ]
    )
    at_t1 = {
        r.field: float(r.value)
        for r in derive_macro_features(pit, as_of=_dt(spec["rev1"]["available_at"]))
    }
    assert at_t1[spec["derived_field"]] == spec["rev1"]["value"]
    pit.upsert_records(
        [
            PointInTimeRecord(
                event_time=event_time,
                available_at=_dt(spec["rev2"]["available_at"]),
                source="fred",
                entity_id=spec["entity_id"],
                field=spec["field"],
                value=spec["rev2"]["value"],
                revision_id=spec["rev2"]["revision_id"],
            )
        ]
    )
    at_t2 = {
        r.field: float(r.value)
        for r in derive_macro_features(pit, as_of=_dt(spec["rev2"]["available_at"]))
    }
    assert at_t2[spec["derived_field"]] == spec["rev2"]["value"]
    assert pit.record_count == 2
    still_t1 = {
        r.field: float(r.value)
        for r in derive_macro_features(pit, as_of=_dt(spec["rev1"]["available_at"]))
    }
    assert still_t1[spec["derived_field"]] == spec["rev1"]["value"]


def test_class_sec_acceptance_vs_filing_prefers_acceptance(
    corpus: dict, tmp_path: Path
) -> None:
    from src.intel.connectors.sec_edgar import parse_8k_events
    from src.intel.store import IntelStore

    spec = corpus["fixture_classes"]["sec_acceptance_vs_filing"]
    case_a = spec["case_a"]
    payload = {
        "cik": int(case_a["cik"]),
        "recent": {
            "form": ["8-K"],
            "filingDate": [case_a["filing_date"]],
            "accessionNumber": [case_a["accession"]],
            "acceptanceDateTime": [case_a["acceptance_datetime"]],
            "items": [case_a["items"][0]],
        },
    }
    result = parse_8k_events(payload, ticker=case_a["ticker"])
    assert len(result.events) == 1
    event = result.events[0]
    assert event.available_at == _dt(case_a["acceptance_datetime"])
    store = IntelStore(tmp_path / "sec.db")
    store.append([event])
    assert len(store.events_as_of(_dt(case_a["t_before_acceptance"]))) == 0
    assert len(store.events_as_of(_dt(case_a["t_at_acceptance"]))) == 1


def test_class_republished_wire_duplicate_rejected_gate3(
    corpus: dict, tmp_path: Path
) -> None:
    from src.intel.store import IntelStore

    spec = corpus["fixture_classes"]["republished_wire_duplicate"]
    as_of = _dt(corpus["as_of"])

    def build(url: str, event_time: str, available_at: str) -> IntelEvent:
        raw = {"natural_key": "rd08-dup-source", "field": "news"}
        return IntelEvent(
            event_id=compute_event_id("gdelt", "rd08-dup-source", _dt(available_at)),
            source="gdelt",
            source_version="1.0.0",
            event_time=_dt(event_time),
            available_at=_dt(available_at),
            retrieved_at=_dt(available_at),
            entity_ids=tuple(spec["entity_ids"]),
            title=spec["title"],
            body=spec["title"],
            url=url,
            content_hash=compute_content_hash(raw),
            revision_id="rd08-dup-source",
            raw=raw,
            ontology_version=DEFAULT_ONTOLOGY.ontology_version,
            filter_version=FILTER_VERSION,
        )

    original = build(
        spec["original_url"],
        spec["original_event_time"],
        spec["original_available_at"],
    )
    copied = build(
        spec["copy_url"],
        spec["copy_event_time"],
        spec["copy_available_at"],
    )
    verdict_orig = apply_filter(original, as_of=as_of, known_events=())
    assert verdict_orig.passed is True
    verdict_copy = apply_filter(copied, as_of=as_of, known_events=(original,))
    assert verdict_copy.passed is False
    assert verdict_copy.gate_results[-1].gate == 3
    assert verdict_copy.gate_results[-1].reason == "gate3_duplicate"
    assert verdict_copy.novelty == 0.0
    store = IntelStore(tmp_path / "dup.db")
    store.insert_rejected(verdict_copy)
    assert store.counts()["rejected"] == 1


def test_class_tier3_clickbait_banned_gate2(
    corpus: dict, tmp_path: Path
) -> None:
    from src.intel.store import IntelStore

    cases = corpus["fixture_classes"]["tier3_clickbait"]["cases"]
    as_of = _dt(corpus["as_of"])
    store = IntelStore(tmp_path / "t3.db")
    urls = " ".join(item["url"] for item in cases)
    for domain in ("fool.com", "seekingalpha.com", "zacks.com", "benzinga.com",
                   "marketbeat.com", "yahoo.com"):
        assert domain in urls
    for item in cases:
        raw = {"natural_key": f"rd08-{item['id']}", "field": "news"}
        event = IntelEvent(
            event_id=compute_event_id("gdelt", f"rd08-{item['id']}", as_of),
            source="gdelt",
            source_version="1.0.0",
            event_time=as_of,
            available_at=as_of,
            retrieved_at=as_of,
            entity_ids=("equity:US:AAPL",),
            title="Apple rallies today",
            body="Apple rallies today",
            url=item["url"],
            content_hash=compute_content_hash(raw),
            revision_id=f"rd08-{item['id']}",
            raw=raw,
            ontology_version=DEFAULT_ONTOLOGY.ontology_version,
            filter_version=FILTER_VERSION,
        )
        verdict = apply_filter(event, as_of=as_of, known_events=())
        assert verdict.passed is False, item["id"]
        assert verdict.gate_results[-1].gate == 2, item["id"]
        assert verdict.gate_results[-1].reason in {
            "gate2_banned_tier3",
            "gate2_unknown_domain",
        }
        store.insert_rejected(verdict)
    assert store.counts()["rejected"] == len(cases)


def test_class_ambiguous_tickers_rejected_unless_pinned(
    corpus: dict,
) -> None:
    spec = corpus["fixture_classes"]["ambiguous_tickers"]
    for item in spec["unpinned"]:
        with pytest.raises((AmbiguousEntity, NoCanonicalEntity, OntologyError)):
            DEFAULT_ONTOLOGY.resolve(item["text"])
    for item in spec["disambiguated"]:
        resolved = DEFAULT_ONTOLOGY.resolve(
            item["text"],
            ticker_hint=item.get("ticker_hint"),
            asset_class=item.get("asset_class"),
        )
        assert [e.entity_id for e in resolved] == [item["expected_entity_id"]]


def test_class_macro_retroactive_revision_no_rewrite(
    corpus: dict, tmp_path: Path
) -> None:
    from src.data import PointInTimeFeatureStore, PointInTimeRecord
    from src.intel.features import (
        derive_macro_features,
        query_macro_features_asof,
    )

    spec = corpus["fixture_classes"]["macro_retroactive_revision"]
    pit = PointInTimeFeatureStore(storage_path=str(tmp_path / "retro"))
    event_time = _dt(spec["event_time"])
    pit.upsert_records(
        [
            PointInTimeRecord(
                event_time=event_time,
                available_at=_dt(spec["rev1"]["available_at"]),
                source="fred",
                entity_id=spec["entity_id"],
                field=spec["field"],
                value=spec["rev1"]["value"],
                revision_id=spec["rev1"]["revision_id"],
            )
        ]
    )
    before = query_macro_features_asof(pit, as_of=_dt(spec["t_before"]))
    pit.upsert_records(
        [
            PointInTimeRecord(
                event_time=event_time,
                available_at=_dt(spec["rev2"]["available_at"]),
                source="fred",
                entity_id=spec["entity_id"],
                field=spec["field"],
                value=spec["rev2"]["value"],
                revision_id=spec["rev2"]["revision_id"],
            )
        ]
    )
    after = query_macro_features_asof(pit, as_of=_dt(spec["t_before"]))
    assert after == before
    derived_after = {
        r.field: float(r.value)
        for r in derive_macro_features(pit, as_of=_dt(spec["t_after"]))
    }
    assert derived_after[spec["derived_field"]] == spec["rev2"]["value"]


def test_class_future_dated_event_rejected_or_skipped(
    corpus: dict, tmp_path: Path
) -> None:
    from src.intel.service import IntelService
    from src.intel.store import IntelStore

    spec = corpus["fixture_classes"]["future_dated_event"]
    sub_a = spec["subcase_a"]
    raw_a = {"natural_key": "rd08-future-a", "field": "news"}
    with pytest.raises((IntelValidationError, ValueError)):
        IntelEvent(
            event_id=compute_event_id(
                sub_a["source"], "rd08-future-a", _dt(sub_a["available_at"])
            ),
            source=sub_a["source"],
            source_version="1.0.0",
            event_time=_dt(sub_a["event_time"]),
            available_at=_dt(sub_a["available_at"]),
            retrieved_at=_dt(sub_a["available_at"]),
            entity_ids=tuple(sub_a["entity_ids"]),
            title=sub_a["title"],
            body=sub_a["title"],
            url=sub_a["url"],
            content_hash=compute_content_hash(raw_a),
            revision_id="rd08-future-a",
            raw=raw_a,
            ontology_version=DEFAULT_ONTOLOGY.ontology_version,
            filter_version=FILTER_VERSION,
        )
    sub_b = spec["subcase_b"]
    raw_b = {"natural_key": "rd08-future-b", "field": "news"}
    future_event = IntelEvent(
        event_id=compute_event_id(
            sub_b["source"], "rd08-future-b", _dt(sub_b["available_at"])
        ),
        source=sub_b["source"],
        source_version="1.0.0",
        event_time=_dt(sub_b["event_time"]),
        available_at=_dt(sub_b["available_at"]),
        retrieved_at=_dt(sub_b["available_at"]),
        entity_ids=tuple(sub_b["entity_ids"]),
        title=sub_b["title"],
        body=sub_b["title"],
        url=sub_b["url"],
        content_hash=compute_content_hash(raw_b),
        revision_id="rd08-future-b",
        raw=raw_b,
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
    )
    store = IntelStore(tmp_path / "future.db")
    service = IntelService(store)
    result = service.ingest([future_event], as_of=_dt(sub_b["as_of"]))
    assert len(result.skipped_future) == 1
    assert len(result.ingested) == 0
    assert len(store.events_as_of(_dt(sub_b["as_of"]))) == 0


# ---------------------------------------------------------------------------
# Evaluator-level exactness, determinism, and leakage proof
# ---------------------------------------------------------------------------


def test_evaluate_rd08_all_classes_pass_and_match_pinned(
    corpus: dict, report_dict: dict
) -> None:
    assert EVAL_RD08_VERSION == "1.0.0"
    assert report_dict["eval_version"] == "1.0.0"
    assert report_dict["filter_version"] == FILTER_VERSION == "4g-v1"
    assert (
        report_dict["ontology_version"]
        == DEFAULT_ONTOLOGY.ontology_version
        == "1.0.0"
    )
    assert report_dict["corpus_schema_version"] == corpus["schema_version"]
    assert report_dict == corpus["pinned_summary"]
    assert report_dict["all_passed"] is True
    assert report_dict["leakage_violations"] == 0
    classes = {row["fixture_class"]: row for row in report_dict["class_results"]}
    assert set(classes) == REQUIRED_CLASSES
    for fixture_class, row in classes.items():
        assert row["passed"] is True, fixture_class
        assert row["failures"] == [], fixture_class
        assert row["cases_tested"] > 0, fixture_class


def test_entity_disambiguation_metrics_exact(report_dict: dict) -> None:
    metrics = report_dict["entity_metrics"]
    assert metrics == {
        "total_cases": 40,
        "tp": 21,
        "fp": 0,
        "fn": 0,
        "tn": 19,
        "precision": 1.0,
        "recall": 1.0,
        "f1": 1.0,
        "psq_psqh_collisions": 0,
        "unpinned_ambiguous_leaks": 0,
    }
    assert metrics["psq_psqh_collisions"] == 0
    assert metrics["unpinned_ambiguous_leaks"] == 0
    assert report_dict["leakage_violations"] == 0


def test_evaluate_rd08_is_deterministic() -> None:
    first = evaluate_rd08().to_dict()
    second = evaluate_rd08().to_dict()
    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert first["entity_metrics"] == second["entity_metrics"]


def _import_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_no_network_or_llm_imports_in_evaluator_or_tests() -> None:
    for path in (EVAL_PATH, Path(__file__).resolve()):
        assert _import_roots(path).isdisjoint(FORBIDDEN_IMPORT_ROOTS), path
    eval_source = EVAL_PATH.read_text(encoding="utf-8")
    for token in ("httpx", "requests.", "openai", "anthropic"):
        assert token not in eval_source


# ---------------------------------------------------------------------------
# Wave 3 exit criteria (recomputed independently of the evaluator)
# ---------------------------------------------------------------------------


def test_exit_append_only_store_rejects_mutation(tmp_path: Path) -> None:
    from src.intel.store import IntelStore

    as_of = datetime(2026, 4, 1, 12, tzinfo=timezone.utc)
    raw = {"natural_key": "rd08-exit", "field": "news"}
    event = IntelEvent(
        event_id=compute_event_id("gdelt", "rd08-exit", as_of),
        source="gdelt",
        source_version="1.0.0",
        event_time=as_of,
        available_at=as_of,
        retrieved_at=as_of,
        entity_ids=("equity:US:AAPL",),
        title="Apple announces earnings today",
        body="Apple announces earnings today",
        url="https://www.reuters.com/aapl-synthetic",
        content_hash=compute_content_hash(raw),
        revision_id="rd08-exit",
        raw=raw,
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
    )
    store = IntelStore(tmp_path / "exit.db")
    store.append([event])
    connection = sqlite3.connect(str(store.path))
    try:
        for statement in (
            f"UPDATE events SET title='x' WHERE event_id='{event.event_id}'",
            f"DELETE FROM events WHERE event_id='{event.event_id}'",
        ):
            with pytest.raises(sqlite3.Error) as excinfo:
                connection.execute(statement)
            assert "append-only" in str(excinfo.value)
            connection.rollback()
    finally:
        connection.close()


def test_exit_all_configured_symbols_in_ontology() -> None:
    import config

    symbols = (
        list(config.CORE_UNIVERSE)
        + list(config.HEDGE_UNIVERSE)
        + list(config.RATE_GUARD_SYMBOLS)
        + [config.SWEEP_SYMBOL]
    )
    for symbol in symbols:
        try:
            DEFAULT_ONTOLOGY.resolve_exact(symbol)
            continue
        except AmbiguousEntity:
            found = False
            for asset_class in ("etf", "equity", "crypto", "macro"):
                try:
                    DEFAULT_ONTOLOGY.resolve_exact(
                        symbol, asset_class=asset_class
                    )
                    found = True
                    break
                except (AmbiguousEntity, NoCanonicalEntity, OntologyError):
                    continue
            assert found, symbol
    assert config.LEGACY_NEWS_ENABLED is False
    assert config.LLM_MODEL == "deepseek/deepseek-v4.1-flash-1017"


def test_exit_criteria_checks_in_report(report_dict: dict) -> None:
    assert report_dict["exit_criteria_checks"] == {
        "all_configured_symbols_in_ontology": True,
        "append_only_store": True,
        "legacy_news_disabled": True,
        "llm_model_unchanged": True,
    }


# ---------------------------------------------------------------------------
# Research artifact
# ---------------------------------------------------------------------------


def test_artifact_exists_and_documents_all_classes() -> None:
    assert REPORT_PATH.is_file()
    report = REPORT_PATH.read_text(encoding="utf-8")
    assert len(report) > 8000
    lowered = report.lower()
    for fixture_class in sorted(REQUIRED_CLASSES):
        assert fixture_class in report, fixture_class
    for phase in (
        "executive summary",
        "adversarial fixture suite",
        "leakage proof",
        "caveats",
        "references",
    ):
        assert phase in lowered
    assert "2026-12-05" in report
    assert "D-029" in report
    assert "D-030" in report
    assert "RD-01" in report
    assert "synthetic" in lowered
    assert "no live" in lowered or "never" in lowered


def test_artifact_pins_exact_metrics(report_dict: dict) -> None:
    report = REPORT_PATH.read_text(encoding="utf-8")
    metrics = report_dict["entity_metrics"]
    assert f"tp = {metrics['tp']}" in report
    assert f"fp = {metrics['fp']}" in report
    assert f"fn = {metrics['fn']}" in report
    assert f"tn = {metrics['tn']}" in report
    assert f"precision = {metrics['precision']}" in report
    assert f"recall = {metrics['recall']}" in report
    assert f"f1 = {metrics['f1']}" in report
    assert f"total_cases = {metrics['total_cases']}" in report
    assert "psq_psqh_collisions = 0" in report
    assert "unpinned_ambiguous_leaks = 0" in report
    assert "leakage_violations = 0" in report
    assert "tp = 21" in report
    assert "tn = 19" in report
    assert "python -m src.intel.eval_rd08" in report


def test_artifact_wave3_status_table_not_self_certified() -> None:
    report = REPORT_PATH.read_text(encoding="utf-8")
    for token in (
        "SPEC-W3-01",
        "SPEC-W3-02",
        "SPEC-W3-03",
        "SPEC-W3-04",
        "SPEC-W3-05",
        "SPEC-W3-06",
        "SPEC-W3-07",
        "SPEC-W3-08",
        "SPEC-W3-09",
        "SPEC-W3-10",
        "SPEC-W3-11",
        "SPEC-W3-12",
    ):
        assert token in report
    for sha in (
        "015036b",
        "4b1dc73",
        "fc9ac08",
        "44b3cde",
        "fc98b28",
        "4a1985a",
        "68d68eb",
        "050b14b",
        "b956f51",
        "d973ac7",
        "482db2e",
    ):
        assert sha in report, sha
    for test_file in (
        "test_intel_store.py",
        "test_ontology.py",
        "test_sec_edgar.py",
        "test_fred_features.py",
        "test_gpr.py",
        "test_gdelt.py",
        "test_prediction_market_connectors.py",
        "test_recorder.py",
        "test_filter.py",
        "test_intel_integration.py",
        "test_rd01_rubric.py",
        "test_rd08_adversarial.py",
    ):
        assert test_file in report, test_file
    line_12 = next(
        line for line in report.splitlines() if "SPEC-W3-12" in line
    )
    assert "PENDING INDEPENDENT REVIEWER GATE" in line_12
    assert "| PASS |" not in line_12
    assert report.count("PASS") >= 11
    assert "PENDING INDEPENDENT REVIEWER GATE" in report
