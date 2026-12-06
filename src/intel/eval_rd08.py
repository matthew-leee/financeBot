"""RD-08 adversarial fixtures, leakage proof, and Wave 3 exit invariants (SPEC-W3-12).

Pure, deterministic, 100% offline: zero network or LLM imports. Temporary
``IntelStore`` / ``PointInTimeFeatureStore`` instances live under
``tempfile.TemporaryDirectory()`` in ``/tmp`` so evaluation never creates
files in the repository. Every metric is recomputed from the checked-in
corpus ``tests/intel/fixtures/rd08_adversarial_corpus.json`` against the
real production modules.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config

from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.intel.connectors.sec_edgar import (
    FALLBACK_LAG_DAYS,
    parse_8k_events,
    parse_form4_xml,
)
from src.intel.features import (
    derive_macro_features,
    materialize_macro_features,
    query_macro_features_asof,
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
from src.intel.service import IntelService
from src.intel.store import IntelStore

EVAL_RD08_VERSION = "1.0.0"
DEFAULT_CORPUS_PATH = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "intel"
    / "fixtures"
    / "rd08_adversarial_corpus.json"
)

_PSQQ = "etf:US:PSQ"
_PSQH = "equity:US:PSQH"
_SYMBOL_SCOPED_FIELDS = (
    "intel:entity_precision",
    "intel:novelty_weighted_count",
    "intel:material_8k_count_5d",
    "intel:insider_cluster_score_14d",
    "intel:causal_horizon_mode",
)
_TIER3_REASONS = {"gate2_banned_tier3", "gate2_tier3_banned", "gate2_unknown_domain", "gate2_invalid_url"}


@dataclass(frozen=True)
class ClassCheckResult:
    fixture_class: str
    passed: bool
    cases_tested: int
    failures: tuple[str, ...] = ()
    details: str = ""


@dataclass(frozen=True)
class EntityDisambiguationMetrics:
    total_cases: int
    tp: int
    fp: int
    fn: int
    tn: int
    precision: float
    recall: float
    f1: float
    psq_psqh_collisions: int
    unpinned_ambiguous_leaks: int


@dataclass(frozen=True)
class Rd08EvaluationReport:
    eval_version: str
    ontology_version: str
    filter_version: str
    corpus_schema_version: str
    all_passed: bool
    leakage_violations: int
    entity_metrics: EntityDisambiguationMetrics
    class_results: tuple[ClassCheckResult, ...]
    exit_criteria_checks: dict[str, bool] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_version": self.eval_version,
            "ontology_version": self.ontology_version,
            "filter_version": self.filter_version,
            "corpus_schema_version": self.corpus_schema_version,
            "all_passed": self.all_passed,
            "leakage_violations": self.leakage_violations,
            "entity_metrics": asdict(self.entity_metrics),
            "class_results": [
                {
                    "fixture_class": c.fixture_class,
                    "passed": c.passed,
                    "cases_tested": c.cases_tested,
                    "failures": list(c.failures),
                    "details": c.details,
                }
                for c in self.class_results
            ],
            "exit_criteria_checks": dict(sorted(self.exit_criteria_checks.items())),
        }


def _dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _mk_event(
    natural_key: str,
    source: str,
    entity_ids: tuple[str, ...],
    title: str,
    body: str,
    url: str | None,
    event_time: datetime,
    available_at: datetime,
    raw_extra: dict[str, Any] | None = None,
) -> IntelEvent:
    raw: dict[str, Any] = {"natural_key": natural_key}
    if raw_extra:
        raw.update(raw_extra)
    return IntelEvent(
        event_id=compute_event_id(source, natural_key, available_at),
        source=source,
        source_version="1.0.0",
        event_time=event_time,
        available_at=available_at,
        retrieved_at=available_at,
        entity_ids=entity_ids,
        title=title,
        body=body,
        url=url,
        content_hash=compute_content_hash(raw),
        revision_id=natural_key,
        raw=raw,
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
    )


def _check_psq_vs_psqh(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    leakage = 0
    cases = 0
    headlines = corpus["fixture_classes"]["psq_vs_psqh"]["headlines"]
    for item in headlines:
        cases += 1
        expected = item.get("expected_entity_id")
        try:
            resolved = tuple(
                e.entity_id
                for e in DEFAULT_ONTOLOGY.resolve(item["text"])
            )
            got: str | None = resolved[0] if len(resolved) == 1 else None
            if len(resolved) > 1:
                failures.append(
                    f"{item['id']}: resolved to multiple {list(resolved)}"
                )
        except (AmbiguousEntity, NoCanonicalEntity, OntologyError):
            got = None
        if item["expected_outcome"] == "resolve":
            if got != expected:
                failures.append(
                    f"{item['id']}: expected {expected}, got {got}"
                )
                if got in (_PSQQ, _PSQH):
                    leakage += 1
        else:
            if got is not None:
                failures.append(
                    f"{item['id']}: expected reject, got {got}"
                )
    cases += 1
    psq = DEFAULT_ONTOLOGY.resolve_exact("PSQ")
    psqh = DEFAULT_ONTOLOGY.resolve_exact("PSQH")
    if not (
        psq.entity_id == _PSQQ
        and psqh.entity_id == _PSQH
        and psq.cik == "0001174610"
        and psqh.cik == "0001847064"
        and psq.legal_name != psqh.legal_name
    ):
        failures.append("PSQ/PSQH canonical identities differ check failed")
    cases += 1
    probe = corpus["fixture_classes"]["psq_vs_psqh"]["service_probe"]
    store = IntelStore(workdir / "psq.db")
    service = IntelService(store)
    entity = DEFAULT_ONTOLOGY.resolve(probe["title"])
    if len(entity) != 1:
        failures.append("service probe title did not resolve to one entity")
    else:
        event = _mk_event(
            "rd08-psqh-probe",
            probe["source"],
            (entity[0].entity_id,),
            probe["title"],
            probe["body"],
            probe["url"],
            _dt(probe["event_time"]),
            _dt(probe["available_at"]),
            {"field": "news"},
        )
        as_of = _dt(corpus["as_of"])
        result = service.ingest([event], as_of=as_of)
        if len(result.ingested) != 1:
            failures.append("PSQH probe was not ingested (expected 1)")
        else:
            pit = PointInTimeFeatureStore(storage_path=str(workdir / "psq-pit"))
            materialized = service.derive_intel_features(
                symbols=probe["symbols"], as_of=as_of
            )
            pit.upsert_records(materialized.records)
            pit.upsert_records(materialized.absence_records)
            frame = pit.query_asof(
                entity_ids=probe["symbols"], fields=None, as_of=as_of
            )
            missing_cols = {
                f: frame.loc["PSQ", f"{f}_missing"] for f in probe["symbol_scoped_fields"]
            }
            if not all(m == 1.0 for m in missing_cols.values()):
                failures.append(
                    f"PSQ leaked symbol features: {missing_cols}"
                )
                leakage += 1
            psqh_precision_missing = frame.loc[
                "PSQH", "intel:entity_precision_missing"
            ]
            if float(psqh_precision_missing) != 0.0:
                failures.append("PSQH did not receive its own intel features")
    return (
        ClassCheckResult("psq_vs_psqh", not failures, cases, tuple(failures)),
        leakage,
    )


def _check_fred_same_day(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    leakage = 0
    cases = 0
    spec = corpus["fixture_classes"]["fred_same_day_revisions"]
    pit = PointInTimeFeatureStore(storage_path=str(workdir / "fred-pit"))
    event_time = _dt(spec["event_time"])
    t1 = _dt(spec["rev1"]["available_at"])
    t2 = _dt(spec["rev2"]["available_at"])
    rev1 = PointInTimeRecord(
        event_time=event_time,
        available_at=t1,
        source="fred",
        entity_id=spec["entity_id"],
        field=spec["field"],
        value=spec["rev1"]["value"],
        revision_id=spec["rev1"]["revision_id"],
    )
    rev2 = PointInTimeRecord(
        event_time=event_time,
        available_at=t2,
        source="fred",
        entity_id=spec["entity_id"],
        field=spec["field"],
        value=spec["rev2"]["value"],
        revision_id=spec["rev2"]["revision_id"],
    )
    pit.upsert_records([rev1])
    derived1 = {
        r.field: (float(r.value), r.revision_id)
        for r in derive_macro_features(pit, as_of=t1)
    }
    cases += 1
    if derived1.get(spec["derived_field"], (None,))[0] != spec["rev1"]["value"]:
        failures.append("rev-1 value not returned at T1")
    pit.upsert_records([rev2])
    derived2 = {
        r.field: (float(r.value), r.revision_id)
        for r in derive_macro_features(pit, as_of=t2)
    }
    cases += 1
    if derived2.get(spec["derived_field"], (None,))[0] != spec["rev2"]["value"]:
        failures.append("rev-2 value not returned at T2")
    cases += 1
    if pit.record_count != 2:
        failures.append(f"both vintages not retained: count={pit.record_count}")
        leakage += 1
    cases += 2
    rev1_after = {
        r.field: float(r.value)
        for r in derive_macro_features(pit, as_of=t1)
    }
    if rev1_after.get(spec["derived_field"]) != spec["rev1"]["value"]:
        failures.append("rev-1 value changed after rev-2 ingest (history mutated)")
        leakage += 1
    stored = {
        r.revision_id: r.available_at for r in pit._by_key.values()
    }
    if stored.get(spec["rev1"]["revision_id"]) != t1:
        failures.append("rev-1 available_at mutated after rev-2 ingest")
        leakage += 1
    return (
        ClassCheckResult(
            "fred_same_day_revisions", not failures, cases, tuple(failures)
        ),
        leakage,
    )


def _check_sec_acceptance(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    leakage = 0
    cases = 0
    spec = corpus["fixture_classes"]["sec_acceptance_vs_filing"]
    case_a = spec["case_a"]
    payload_a = {
        "cik": int(case_a["cik"]),
        "recent": {
            "form": ["8-K"],
            "filingDate": [case_a["filing_date"]],
            "accessionNumber": [case_a["accession"]],
            "acceptanceDateTime": [case_a["acceptance_datetime"]],
            "items": [case_a["items"][0]],
        },
    }
    result_a = parse_8k_events(payload_a, ticker=case_a["ticker"])
    cases += 1
    if len(result_a.events) != 1:
        failures.append("8-K case A produced no events")
    else:
        event = result_a.events[0]
        cases += 1
        if event.available_at != _dt(case_a["acceptance_datetime"]):
            failures.append("8-K case A available_at != acceptanceDateTime")
        store = IntelStore(workdir / "sec.db")
        store.append([event])
        cases += 1
        if len(store.events_as_of(_dt(case_a["t_before_acceptance"]))) != 0:
            failures.append("8-K visible before acceptance")
            leakage += 1
        cases += 1
        if len(store.events_as_of(_dt(case_a["t_at_acceptance"]))) != 1:
            failures.append("8-K not visible at acceptance")
    case_b = spec["case_b"]
    payload_b = {
        "cik": int(case_b["cik"]),
        "recent": {
            "form": ["8-K"],
            "filingDate": [case_b["filing_date"]],
            "accessionNumber": [case_b["accession"]],
            "items": [case_b["items"][0]],
        },
    }
    result_b = parse_8k_events(payload_b, ticker=case_b["ticker"])
    cases += 1
    if len(result_b.events) != 1:
        failures.append("8-K case B produced no events")
    else:
        available_b = result_b.events[0].available_at
        cases += 1
        from datetime import timedelta

        expected = _dt(case_b["filing_date"] + "T00:00:00+00:00") + timedelta(
            days=float(case_b["fallback_lag_days"])
        )
        if available_b != expected:
            failures.append(
                f"8-K case B fallback: {available_b.isoformat()} != {expected.isoformat()}"
            )
        cases += 1
        if available_b <= _dt(case_b["filing_date"] + "T00:00:00+00:00"):
            failures.append("8-K case B available on filing date (early availability)")
            leakage += 1
        cases += 1
        result_b3 = parse_8k_events(
            payload_b,
            ticker=case_b["ticker"],
            fallback_lag_days=float(case_b["fallback_lag_days_explicit"]),
        )
        if len(result_b3.events) != 1:
            failures.append("8-K explicit +3d fallback produced no events")
        else:
            store_b = IntelStore(workdir / "secb.db")
            store_b.append([result_b3.events[0]])
            if len(
                store_b.events_as_of(_dt(case_b["t_on_filing_date"]))
            ) != 0:
                failures.append("8-K case B visible on filing date via store")
                leakage += 1
    form4 = spec["form4"]
    result_f = parse_form4_xml(
        form4["xml"],
        issuer_cik=form4["issuer_cik"],
        accession=form4["accession"],
    )
    cases += 1
    if len(result_f.purchases) != 1:
        failures.append("Form 4 missing-acceptance parse produced no purchases")
    else:
        from datetime import timedelta

        expected_f = _dt(form4["transaction_date"] + "T00:00:00+00:00") + timedelta(
            days=3
        )
        if result_f.purchases[0].acceptance_time != expected_f:
            failures.append(
                f"Form 4 fallback: {result_f.purchases[0].acceptance_time.isoformat()} != {expected_f.isoformat()}"
            )
        cases += 1
        result_f2 = parse_form4_xml(
            form4["xml"],
            issuer_cik=form4["issuer_cik"],
            accession=form4["accession"],
            acceptance_time=_dt(form4["acceptance_time"]),
        )
        if len(result_f2.purchases) != 1:
            failures.append("Form 4 with acceptance produced no purchases")
        elif result_f2.purchases[0].acceptance_time != _dt(form4["acceptance_time"]):
            failures.append("Form 4 acceptance_time not honored")
    return (
        ClassCheckResult(
            "sec_acceptance_vs_filing", not failures, cases, tuple(failures)
        ),
        leakage,
    )


def _check_republished(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    cases = 0
    spec = corpus["fixture_classes"]["republished_wire_duplicate"]
    as_of = _dt(corpus["as_of"])
    store = IntelStore(workdir / "dup.db")
    raw = {"field": "news"}
    original = _mk_event(
        "rd08-dup-source",
        spec["source"],
        tuple(spec["entity_ids"]),
        spec["title"],
        spec["title"],
        spec["original_url"],
        _dt(spec["original_event_time"]),
        _dt(spec["original_available_at"]),
        raw,
    )
    copied = _mk_event(
        "rd08-dup-source",
        spec["source"],
        tuple(spec["entity_ids"]),
        spec["title"],
        spec["title"],
        spec["copy_url"],
        _dt(spec["copy_event_time"]),
        _dt(spec["copy_available_at"]),
        raw,
    )
    cases += 1
    verdict_orig = apply_filter(original, as_of=as_of, known_events=())
    if not verdict_orig.passed:
        failures.append(f"original did not pass: {[g.reason for g in verdict_orig.gate_results]}")
    cases += 1
    verdict_copy = apply_filter(copied, as_of=as_of, known_events=(original,))
    if verdict_copy.passed:
        failures.append("republished copy passed (expected gate3_duplicate)")
    else:
        last = verdict_copy.gate_results[-1]
        if last.gate != 3 or last.reason != "gate3_duplicate" or verdict_copy.novelty != 0.0:
            failures.append(
                f"copy verdict {last.gate}/{last.reason} novelty={verdict_copy.novelty}"
            )
        store.insert_rejected(verdict_copy)
        if store.counts().get("rejected") != 1:
            failures.append("copy rejection not recorded in IntelStore.rejected")
    return (
        ClassCheckResult(
            "republished_wire_duplicate", not failures, cases, tuple(failures)
        ),
        0,
    )


def _check_tier3(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    cases_list = corpus["fixture_classes"]["tier3_clickbait"]["cases"]
    cases = 0
    as_of = _dt(corpus["as_of"])
    store = IntelStore(workdir / "t3.db")
    for item in cases_list:
        cases += 1
        event = _mk_event(
            f"rd08-{item['id']}",
            "gdelt",
            ("equity:US:AAPL",),
            "Apple rallies today",
            "Apple rallies today",
            item["url"],
            as_of,
            as_of,
            {"field": "news"},
        )
        verdict = apply_filter(event, as_of=as_of, known_events=())
        if verdict.passed:
            failures.append(f"{item['id']}: tier3 event passed")
            continue
        last = verdict.gate_results[-1]
        if last.gate != 2 or last.reason not in _TIER3_REASONS:
            failures.append(
                f"{item['id']}: gate={last.gate} reason={last.reason}"
            )
        else:
            store.insert_rejected(verdict)
    if store.counts().get("rejected") != len(cases_list):
        failures.append(
            f"rejected count {store.counts().get('rejected')} != {len(cases_list)}"
        )
    return (
        ClassCheckResult("tier3_clickbait", not failures, cases, tuple(failures)),
        0,
    )


def _check_ambiguous(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    cases = 0
    _ = workdir
    spec = corpus["fixture_classes"]["ambiguous_tickers"]
    for item in spec["unpinned"]:
        cases += 1
        try:
            resolved = DEFAULT_ONTOLOGY.resolve(item["text"])
            if len(resolved) != 0:
                failures.append(
                    f"{item['id']}: unpinned resolved to {[e.entity_id for e in resolved]}"
                )
        except (AmbiguousEntity, NoCanonicalEntity, OntologyError):
            pass
        event = _mk_event(
            f"rd08-{item['id']}",
            "gdelt",
            (),
            item["text"],
            item["text"],
            "https://www.reuters.com/aapl-synthetic",
            _dt(corpus["as_of"]),
            _dt(corpus["as_of"]),
            {"field": "news", "mention_text": item["text"]},
        )
        verdict = apply_filter(event, as_of=_dt(corpus["as_of"]), known_events=())
        cases += 1
        if verdict.passed or verdict.gate_results[-1].gate != 1:
            failures.append(f"{item['id']}: filter did not reject at gate 1")
    for item in spec["disambiguated"]:
        cases += 1
        try:
            resolved = tuple(
                e.entity_id
                for e in DEFAULT_ONTOLOGY.resolve(
                    item["text"],
                    ticker_hint=item.get("ticker_hint"),
                    asset_class=item.get("asset_class"),
                )
            )
        except (AmbiguousEntity, NoCanonicalEntity, OntologyError) as exc:
            failures.append(f"{item['id']}: disambiguated raised {type(exc).__name__}")
            continue
        if list(resolved) != [item["expected_entity_id"]]:
            failures.append(
                f"{item['id']}: expected {item['expected_entity_id']}, got {list(resolved)}"
            )
    return (
        ClassCheckResult("ambiguous_tickers", not failures, cases, tuple(failures)),
        0,
    )


def _check_macro_retroactive(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    leakage = 0
    cases = 0
    spec = corpus["fixture_classes"]["macro_retroactive_revision"]
    pit = PointInTimeFeatureStore(storage_path=str(workdir / "retro-pit"))
    event_time = _dt(spec["event_time"])
    rev1 = PointInTimeRecord(
        event_time=event_time,
        available_at=_dt(spec["rev1"]["available_at"]),
        source="fred",
        entity_id=spec["entity_id"],
        field=spec["field"],
        value=spec["rev1"]["value"],
        revision_id=spec["rev1"]["revision_id"],
    )
    rev2 = PointInTimeRecord(
        event_time=event_time,
        available_at=_dt(spec["rev2"]["available_at"]),
        source="fred",
        entity_id=spec["entity_id"],
        field=spec["field"],
        value=spec["rev2"]["value"],
        revision_id=spec["rev2"]["revision_id"],
    )
    t_before = _dt(spec["t_before"])
    t_after = _dt(spec["t_after"])
    pit.upsert_records([rev1])
    materialize_macro_features(pit, as_of=t_before)
    before = query_macro_features_asof(pit, as_of=t_before)
    derived_before = {
        r.field: (float(r.value), r.revision_id)
        for r in derive_macro_features(pit, as_of=t_before)
    }
    cases += 1
    if derived_before.get(spec["derived_field"], (None,))[0] != spec["rev1"]["value"]:
        failures.append("pre-revision derived value incorrect")
    pit.upsert_records([rev2])
    materialize_macro_features(pit, as_of=t_after)
    after_before = query_macro_features_asof(pit, as_of=t_before)
    derived_after_before = {
        r.field: (float(r.value), r.revision_id)
        for r in derive_macro_features(pit, as_of=t_before)
    }
    cases += 1
    if after_before != before:
        failures.append("query at T_before changed after revision ingest")
        leakage += 1
    cases += 1
    if derived_after_before != derived_before:
        failures.append("derived at T_before changed after revision ingest")
        leakage += 1
    cases += 1
    derived_after = {
        r.field: (float(r.value), r.revision_id)
        for r in derive_macro_features(pit, as_of=t_after)
    }
    if derived_after.get(spec["derived_field"], (None,))[0] != spec["rev2"]["value"]:
        failures.append("post-revision derived value not updated")
    elif derived_after[spec["derived_field"]][1] == derived_before.get(
        spec["derived_field"], (None, None)
    )[1]:
        failures.append("revision_id did not change across vintages")
    cases += 1
    stored_ids = {r.revision_id for r in pit._by_key.values()}
    if not {
        spec["rev1"]["revision_id"],
        spec["rev2"]["revision_id"],
    } <= stored_ids:
        failures.append("both vintages not retained")
        leakage += 1
    return (
        ClassCheckResult(
            "macro_retroactive_revision", not failures, cases, tuple(failures)
        ),
        leakage,
    )


def _check_future(corpus: dict, workdir: Path) -> tuple[ClassCheckResult, int]:
    failures: list[str] = []
    leakage = 0
    cases = 0
    spec = corpus["fixture_classes"]["future_dated_event"]
    sub_a = spec["subcase_a"]
    cases += 1
    try:
        _mk_event(
            "rd08-future-a",
            sub_a["source"],
            tuple(sub_a["entity_ids"]),
            sub_a["title"],
            sub_a["title"],
            sub_a["url"],
            _dt(sub_a["event_time"]),
            _dt(sub_a["available_at"]),
            {"field": "news"},
        )
        failures.append("available_at < event_time constructed without error")
        leakage += 1
    except (IntelValidationError, ValueError):
        pass
    sub_b = spec["subcase_b"]
    as_of = _dt(sub_b["as_of"])
    future_event = _mk_event(
        "rd08-future-b",
        sub_b["source"],
        tuple(sub_b["entity_ids"]),
        sub_b["title"],
        sub_b["title"],
        sub_b["url"],
        _dt(sub_b["event_time"]),
        _dt(sub_b["available_at"]),
        {"field": "news"},
    )
    store = IntelStore(workdir / "future.db")
    service = IntelService(store)
    result = service.ingest([future_event], as_of=as_of)
    cases += 1
    if len(result.skipped_future) != 1 or len(result.ingested) != 0:
        failures.append("future event not skipped cleanly by IntelService.ingest")
        leakage += 1
    cases += 1
    if len(store.events_as_of(as_of)) != 0:
        failures.append("future event visible in IntelStore at as_of")
        leakage += 1
    cases += 1
    pit = PointInTimeFeatureStore(storage_path=str(workdir / "future-pit"))
    pit.upsert_records(
        [
            PointInTimeRecord(
                event_time=_dt(sub_b["event_time"]),
                available_at=_dt(sub_b["available_at"]),
                source="fred",
                entity_id=sub_b["pit_entity_id"],
                field=sub_b["pit_field"],
                value=sub_b["pit_value"],
                revision_id=sub_b["pit_revision_id"],
            )
        ]
    )
    frame = pit.query_asof(
        entity_ids=[sub_b["pit_entity_id"]],
        fields=[sub_b["pit_field"]],
        as_of=as_of,
    )
    if float(frame.loc[sub_b["pit_entity_id"], f"{sub_b['pit_field']}_missing"]) != 1.0:
        failures.append("future PIT record visible at earlier as_of")
        leakage += 1
    return (
        ClassCheckResult("future_dated_event", not failures, cases, tuple(failures)),
        leakage,
    )


def _entity_metrics(cases: list[dict]) -> EntityDisambiguationMetrics:
    tp = fp = fn = tn = 0
    collisions = 0
    leaks = 0
    pair = {_PSQQ, _PSQH}
    for item in cases:
        expected = item.get("expected_entity_id")
        try:
            resolved = tuple(
                e.entity_id
                for e in DEFAULT_ONTOLOGY.resolve(
                    item["text"],
                    ticker_hint=item.get("ticker_hint"),
                    asset_class=item.get("asset_class"),
                )
            )
            got: str | None = resolved[0] if len(resolved) == 1 else None
            if len(resolved) > 1:
                got = None
        except (AmbiguousEntity, NoCanonicalEntity, OntologyError):
            got = None
        if expected is not None and got == expected:
            tp += 1
        elif expected is not None and got is None:
            fn += 1
        elif expected is not None and got is not None and got != expected:
            fp += 1
            fn += 1
            if expected in pair and got in pair and expected != got:
                collisions += 1
        elif expected is None and got is None:
            tn += 1
        else:
            fp += 1
            if item.get("category") == "unpinned_ambiguous":
                leaks += 1
            if (
                expected is None
                and got is not None
                and item.get("category") == "psq_psqh_collision"
                and got in pair
            ):
                collisions += 1
    precision = (tp / (tp + fp)) if (tp + fp) else 1.0
    recall = (tp / (tp + fn)) if (tp + fn) else 1.0
    f1 = (
        (2 * precision * recall / (precision + recall))
        if (precision + recall)
        else 0.0
    )
    return EntityDisambiguationMetrics(
        total_cases=len(cases),
        tp=tp,
        fp=fp,
        fn=fn,
        tn=tn,
        precision=float(precision),
        recall=float(recall),
        f1=float(f1),
        psq_psqh_collisions=collisions,
        unpinned_ambiguous_leaks=leaks,
    )


def _append_only_ok(workdir: Path) -> bool:
    try:
        store = IntelStore(workdir / "exit.db")
        as_of = datetime(2026, 4, 1, 12, tzinfo=timezone.utc)
        event = _mk_event(
            "rd08-exit-probe",
            "gdelt",
            ("equity:US:AAPL",),
            "Apple announces earnings today",
            "Apple announces earnings today",
            "https://www.reuters.com/aapl-synthetic",
            as_of,
            as_of,
            {"field": "news"},
        )
        store.append([event])
        db_path = str(store.path)
        connection = sqlite3.connect(db_path)
        try:
            for statement in (
                "UPDATE events SET title='x' WHERE event_id='" + event.event_id + "'",
                "DELETE FROM events WHERE event_id='" + event.event_id + "'",
                "INSERT OR REPLACE INTO events (event_id, source, source_version, event_time, available_at, retrieved_at, entity_ids, title, body, url, content_hash, revision_id, raw, ontology_version, filter_version, schema_version, inserted_at) VALUES ('"
                + event.event_id
                + "', 'gdelt','1.0.0','2026-04-01T12:00:00+00:00','2026-04-01T12:00:00+00:00','2026-04-01T12:00:00+00:00','[]','x','x',NULL,'"
                + event.content_hash
                + "','"
                + event.revision_id
                + "','{}','"
                + event.ontology_version
                + "','"
                + event.filter_version
                + "',1,'2026-04-01T12:00:00+00:00')",
            ):
                try:
                    connection.execute(statement)
                    connection.commit()
                    return False
                except sqlite3.Error as exc:
                    if "append-only" not in str(exc):
                        return False
        finally:
            connection.close()
        return True
    except Exception:  # noqa: BLE001 - exit check must fail closed
        return False


def _symbols_ok() -> bool:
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
                    DEFAULT_ONTOLOGY.resolve_exact(symbol, asset_class=asset_class)
                    found = True
                    break
                except (AmbiguousEntity, NoCanonicalEntity, OntologyError):
                    continue
            if not found:
                return False
        except (NoCanonicalEntity, OntologyError):
            return False
    return True


def evaluate_rd08(
    corpus_path: str | Path | None = None,
) -> Rd08EvaluationReport:
    path = Path(corpus_path) if corpus_path is not None else DEFAULT_CORPUS_PATH
    corpus = json.loads(path.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        results: list[ClassCheckResult] = []
        leakage = 0
        for check in (
            _check_psq_vs_psqh,
            _check_fred_same_day,
            _check_sec_acceptance,
            _check_republished,
            _check_tier3,
            _check_ambiguous,
            _check_macro_retroactive,
            _check_future,
        ):
            result, leak = check(corpus, workdir)
            results.append(result)
            leakage += leak
        exit_checks = {
            "append_only_store": _append_only_ok(workdir),
            "all_configured_symbols_in_ontology": _symbols_ok(),
            "legacy_news_disabled": config.LEGACY_NEWS_ENABLED is False,
            "llm_model_unchanged": config.LLM_MODEL == "deepseek/deepseek-v4.1-flash-1017",
        }
    metrics = _entity_metrics(list(corpus["entity_disambiguation_cases"]))
    all_passed = (
        all(r.passed for r in results)
        and leakage == 0
        and all(exit_checks.values())
        and metrics.psq_psqh_collisions == 0
        and metrics.unpinned_ambiguous_leaks == 0
    )
    return Rd08EvaluationReport(
        eval_version=EVAL_RD08_VERSION,
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
        corpus_schema_version=str(corpus["schema_version"]),
        all_passed=all_passed,
        leakage_violations=leakage,
        entity_metrics=metrics,
        class_results=tuple(results),
        exit_criteria_checks=exit_checks,
    )


def main() -> int:
    report = evaluate_rd08()
    print(json.dumps(report.to_dict(), sort_keys=True, indent=2))
    return 0 if report.all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
