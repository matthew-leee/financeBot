"""SPEC-W3-10: retire Google-News scraping; wire Intel v2 into the strategist.

Covers: legacy flag (strict-default-off), disabled-by-default RSS adapter,
gated live callers, end-to-end IntelService -> PIT store -> snapshot ->
strategist flow, present/absent indicators, audit traces (I2), PIT replay
equality (I3), no available_at violation (I4) and unchanged expected_return
semantics (I5).
"""
from __future__ import annotations

import itertools
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

import config
from src.data import PointInTimeFeatureStore, PointInTimeRecord
from src.intel.filter import FILTER_VERSION
from src.intel.models import (
    IntelEvent,
    compute_content_hash,
    compute_event_id,
)
from src.intel.ontology import DEFAULT_ONTOLOGY
from src.intel.service import (
    CAUSAL_HORIZON_ENCODING,
    INTEL_FEATURE_FIELDS,
    INTEL_MACRO_FIELDS,
    INTEL_SERVICE_VERSION,
    IntelService,
)
from src.intel.store import IntelStore
from src.strategist import (
    InterdayStrategist,
    StrategistConfig,
)

UTC = timezone.utc
T = datetime(2026, 3, 9, 15, 0, tzinfo=UTC)
AAPL = "equity:US:AAPL"
MSFT = "equity:US:MSFT"

_counter = itertools.count(1)


def _event(
    *,
    source: str,
    title: str,
    body: str = "",
    entity_ids: tuple[str, ...] | None = None,
    event_time: datetime,
    available_at: datetime | None = None,
    url: str | None = None,
    raw_extra: dict | None = None,
) -> IntelEvent:
    n = next(_counter)
    av = available_at or (event_time + timedelta(minutes=5))
    if entity_ids is None:
        entity_ids = () if source in ("fred", "gpr", "gdelt", "polymarket", "kalshi") else (AAPL,)
    raw: dict = {"natural_key": f"w3-10-{source}-{n}", "macro": True} if source == "gpr" else {"natural_key": f"w3-10-{source}-{n}"}
    if raw_extra:
        raw.update(raw_extra)
    return IntelEvent(
        event_id=compute_event_id(source, str(raw["natural_key"]), av),
        source=source,
        source_version="1.0.0",
        event_time=event_time,
        available_at=av,
        retrieved_at=av + timedelta(seconds=1),
        entity_ids=tuple(entity_ids),
        title=title,
        body=body,
        url=url,
        content_hash=compute_content_hash(raw),
        revision_id=f"rev-{n:04d}",
        raw=raw,
        ontology_version=DEFAULT_ONTOLOGY.ontology_version,
        filter_version=FILTER_VERSION,
    )


def _sample_events() -> dict[str, IntelEvent]:
    ev8k = _event(
        source="sec_8k",
        title="Apple 8-K filing 8.01 announcement",
        event_time=T - timedelta(days=1),
        raw_extra={"items": ["8.01"], "form": "8-K"},
    )
    evform4 = _event(
        source="sec_form4",
        title="Apple Form 4 insider purchase cluster",
        event_time=T - timedelta(days=2),
        raw_extra={
            "transaction_code": "P",
            "insiders": ["A", "B", "C"],
            "distinct_insiders": 3,
            "aggregate_usd": 1_000_000.0,
            "cluster_score": 12.5,
            "accessions": ["acc-1"],
        },
    )
    evgpr = _event(
        source="gpr",
        title="GPR geopolitical risk index rises",
        event_time=T - timedelta(days=1),
        raw_extra={"z_score": 2.5, "series": "GPRD", "macro": True},
    )
    evgdelt = _event(
        source="gdelt",
        title="oil pipeline disruption outlook for shipping",
        event_time=T - timedelta(hours=4),
        raw_extra={"shock_categories": ["energy"]},
    )
    rejected = _event(
        source="sec_8k",
        title="Apple 8-K filing 8.01 announcement",
        event_time=T - timedelta(hours=2),
        url="https://www.seekingalpha.com/article/999",
        raw_extra={"items": ["8.01"]},
    )
    future = _event(
        source="sec_8k",
        title="Apple 8-K filing 2.02 announcement",
        event_time=T + timedelta(days=9),
        available_at=T + timedelta(days=10),
        raw_extra={"items": ["2.02"]},
    )
    return {"8k": ev8k, "form4": evform4, "gpr": evgpr, "gdelt": evgdelt,
            "rejected": rejected, "future": future}


def _service_and_store(tmp_path: Path) -> tuple[IntelService, IntelStore]:
    store = IntelStore(str(tmp_path / "intel.db"))
    return IntelService(store, ontology=DEFAULT_ONTOLOGY), store


def _feature_store(tmp_path: Path) -> PointInTimeFeatureStore:
    return PointInTimeFeatureStore(storage_path=str(tmp_path / "pit"))


def _upsert_closes(store: PointInTimeFeatureStore, symbols: tuple[str, ...], days: int = 300) -> None:
    base = T - timedelta(days=days - 1)
    records = [
        PointInTimeRecord(
            event_time=base + timedelta(days=i),
            available_at=base + timedelta(days=i),
            source="alpaca",
            entity_id=symbol,
            field="close",
            value=100.0 + i * 0.1 + (1.0 if symbol == "MSFT" else 0.0),
        )
        for symbol in symbols
        for i in range(days)
    ]
    store.upsert_records(records)


def _strategist(feature_store: PointInTimeFeatureStore, tmp_path: Path) -> InterdayStrategist:
    cfg = StrategistConfig(
        core_universe=("AAPL", "MSFT"),
        hedge_universe=(),
        max_gross_exposure=1.0,
        max_net_exposure=0.6,
        max_symbol_weight=0.15,
        max_hedge_weight=0.25,
        volatility_target=0.12,
        covariance_halflife_days=63,
        covariance_shrinkage=0.2,
        covariance_eigen_floor=1e-8,
        risk_aversion=8.0,
        turnover_penalty_bps=10.0,
        hedge_decay_penalty_bps=15.0,
        min_hedge_effectiveness=0.15,
        news_tau_days=7.0,
        use_max_sharpe=True,
        horizon_days=5,
    )
    return InterdayStrategist(
        config=cfg,
        feature_store=feature_store,
        model_registry=None,
        state_path=str(tmp_path / "strategist_state.json"),
    )


# ---------------------------------------------------------------------------
# 1. Config flag: strict, default off
# ---------------------------------------------------------------------------

def test_config_flag_default_off_and_strict(monkeypatch):
    assert config.LEGACY_NEWS_ENABLED is False
    for bad in ("yes", "on", "enable", "y", "no", "2"):
        monkeypatch.setenv("FINANCEBOT_LEGACY_NEWS_ENABLED", bad)
        with pytest.raises(ValueError):
            config._env_flag_strict("FINANCEBOT_LEGACY_NEWS_ENABLED", False)
    for raw, expected in (("true", True), ("1", True), ("false", False), ("0", False), ("", False)):
        monkeypatch.setenv("FINANCEBOT_LEGACY_NEWS_ENABLED", raw)
        assert config._env_flag_strict("FINANCEBOT_LEGACY_NEWS_ENABLED", False) is expected


def test_config_flag_wired_through_strict_parser():
    text = Path(config.__file__).read_text(encoding="utf-8")
    assert 'LEGACY_NEWS_ENABLED: bool = _env_flag_strict(' in text
    assert '"FINANCEBOT_LEGACY_NEWS_ENABLED", False' in text
    assert config.LLM_MODEL == "deepseek/deepseek-v4.1-flash-1017"


# ---------------------------------------------------------------------------
# 2. Legacy RSS adapter disabled by default
# ---------------------------------------------------------------------------

_RSS_SAMPLE = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>AAPL surges on datacenter demand</title>
<pubDate>Sun, 08 Mar 2026 14:00:00 GMT</pubDate>
<link>https://example.com/a</link></item>
</channel></rss>"""


def test_fetch_symbol_news_disabled_by_default(monkeypatch, capsys):
    monkeypatch.setattr(config, "LEGACY_NEWS_ENABLED", False)
    from src.news import fetch_symbol_news

    calls: list = []
    sleeps: list = []

    def spy_get(url, timeout=20.0):
        calls.append(url)
        return _RSS_SAMPLE

    result = fetch_symbol_news(
        "AAPL", http_get=spy_get, sleeper=sleeps.append, now=T
    )
    assert result == []
    assert calls == []
    assert sleeps == []
    assert "legacy Google News disabled" in capsys.readouterr().out


def test_fetch_symbol_news_works_with_explicit_legacy_flag(capsys):
    from src.news import fetch_symbol_news

    items = fetch_symbol_news(
        "AAPL",
        lookback_days=7,
        http_get=lambda url, timeout=20.0: _RSS_SAMPLE,
        sleeper=lambda s: None,
        now=T,
        legacy_enabled=True,
    )
    assert len(items) == 1
    assert items[0].source == "news:AAPL"


def test_fetch_symbol_news_nonbool_legacy_flag_raises():
    from src.news import fetch_symbol_news

    for bad in ("yes", 1, 0, "true"):
        with pytest.raises(TypeError):
            fetch_symbol_news("AAPL", now=T, legacy_enabled=bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3. Live callers gated behind the flag
# ---------------------------------------------------------------------------

def test_execution_research_file_skips_google_news(monkeypatch, capsys):
    import src.execution

    monkeypatch.setattr(config, "LEGACY_NEWS_ENABLED", False)
    called: list = []

    def spy_news(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("Google News must not be fetched while disabled")

    monkeypatch.setattr("src.news.fetch_symbol_news", spy_news)

    class _DummyMacro:
        def fetch_series(self, **kwargs):
            return []

    result = src.execution._build_research_file(
        "AAPL",
        held_days=3.0,
        prob_up=0.7,
        sentiment_report={},
        now=T,
        http_get=lambda url, timeout=20.0: (_ for _ in ()).throw(AssertionError("no http")),
        fetcher=lambda symbol, lookback_days: None,
        macro_connector=_DummyMacro(),
    )
    assert called == []
    assert "as_of" in result
    assert "neutral news_trajectory=[]" in capsys.readouterr().out


def test_curate_news_corpus_skips_google_news(monkeypatch, capsys):
    import curate_universe

    monkeypatch.setattr(config, "LEGACY_NEWS_ENABLED", False)
    called: list = []

    def spy_news(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("Google News must not be fetched while disabled")

    monkeypatch.setattr("src.news.fetch_policy_news", lambda **kwargs: [])
    monkeypatch.setattr("src.news.fetch_symbol_news", spy_news)

    corpus = curate_universe._news_corpus(["AAPL", "MSFT"], now=T)
    assert corpus["symbols"] == {}
    assert called == []
    assert "neutral degradation" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 4-7. End-to-end service -> PIT -> snapshot -> strategist
# ---------------------------------------------------------------------------

def test_end_to_end_intel_flow(tmp_path):
    service, store = _service_and_store(tmp_path)
    fstore = _feature_store(tmp_path)
    _upsert_closes(fstore, ("AAPL", "MSFT"))
    ev = _sample_events()

    result = service.ingest(
        [ev["8k"], ev["form4"], ev["gpr"], ev["gdelt"], ev["rejected"], ev["future"]],
        as_of=T,
    )
    # Passing events stored (stamped), rejected audited, future skipped.
    assert {e.event_id for e in result.ingested} == {
        ev["8k"].event_id, ev["form4"].event_id, ev["gpr"].event_id, ev["gdelt"].event_id,
    }
    assert [v.event_id for v in result.rejected] == [ev["rejected"].event_id]
    assert [e.event_id for e in result.skipped_future] == [ev["future"].event_id]
    assert ev["future"].event_id not in {e.event_id for e in store.events_as_of(T)}
    rejected_verdicts = store.rejected_verdicts()
    assert [v.event_id for v in rejected_verdicts] == [ev["rejected"].event_id]

    materialized = service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL", "MSFT"], as_of=T
    )

    # Contract constants.
    assert INTEL_SERVICE_VERSION == "1.0.0"
    assert INTEL_MACRO_FIELDS == ("intel:gpr_shock_z", "intel:gdelt_shock_intensity")
    assert CAUSAL_HORIZON_ENCODING == {
        "INTRADAY": 1.0, "DAYS_1_5": 2.0, "WEEKS_1_4": 3.0,
        "MONTHS_1_12": 4.0, "STRUCTURAL": 5.0,
    }

    frame = fstore.query_asof(
        entity_ids=["AAPL", "MSFT"], fields=INTEL_FEATURE_FIELDS, as_of=T
    )
    for field in INTEL_FEATURE_FIELDS:
        assert field in frame.columns
        assert f"{field}_missing" in frame.columns

    novelty_expected = 0.8 * math.exp(-1.0 / 7.0) + 0.8 * math.exp(-2.0 / 7.0)
    assert frame.loc["AAPL", "intel:entity_precision"] == pytest.approx(1.0)
    assert frame.loc["AAPL", "intel:novelty_weighted_count"] == pytest.approx(novelty_expected)
    assert frame.loc["AAPL", "intel:material_8k_count_5d"] == pytest.approx(1.0)
    assert frame.loc["AAPL", "intel:insider_cluster_score_14d"] == pytest.approx(12.5)
    assert frame.loc["AAPL", "intel:gpr_shock_z"] == pytest.approx(2.5)
    assert frame.loc["AAPL", "intel:gdelt_shock_intensity"] == pytest.approx(1.0)
    assert frame.loc["AAPL", "intel:causal_horizon_mode"] == pytest.approx(2.0)
    for field in INTEL_FEATURE_FIELDS:
        assert frame.loc["AAPL", f"{field}_missing"] == 0.0

    # MSFT: symbol-scoped absent (missing 1.0, no fabricated zeros),
    # macro fields present via its own records.
    for field in ("intel:entity_precision", "intel:novelty_weighted_count",
                  "intel:material_8k_count_5d", "intel:insider_cluster_score_14d",
                  "intel:causal_horizon_mode"):
        assert pd.isna(frame.loc["MSFT", field])
        assert frame.loc["MSFT", f"{field}_missing"] == 1.0
    assert frame.loc["MSFT", "intel:gpr_shock_z"] == pytest.approx(2.5)
    assert frame.loc["MSFT", "intel:gdelt_shock_intensity"] == pytest.approx(1.0)

    snapshot = fstore.build_interday_snapshot(
        universe=["AAPL", "MSFT"], as_of=T, news_tau=timedelta(days=7)
    )
    assert "news_intensity" in snapshot.frame.columns
    assert snapshot.frame.loc["AAPL", "intel:entity_precision"] == pytest.approx(1.0)
    assert snapshot.frame.loc["AAPL", "intel:novelty_weighted_count"] == pytest.approx(novelty_expected)
    assert snapshot.frame.loc["MSFT", "intel:entity_precision_missing"] == 1.0
    assert snapshot.lineage["intel_features_present"] == "true"
    assert snapshot.lineage["intel_missing_count"] == "5"

    strategist = _strategist(fstore, tmp_path)
    matrix = strategist.generate_allocation(as_of=T)
    diag = matrix.diagnostics
    assert set(INTEL_FEATURE_FIELDS) == set(diag["intel_present_fields"].split(",")) - {""}
    assert diag["intel_missing_fields"] == ""
    assert diag["intel_entity_precision_mean"] == pytest.approx(1.0)
    assert diag["intel_novelty_weighted_count_sum"] == pytest.approx(novelty_expected)
    assert diag["intel_material_8k_count_5d_sum"] == pytest.approx(1.0)
    assert diag["intel_insider_cluster_score_14d_sum"] == pytest.approx(12.5)
    assert diag["intel_gpr_shock_z"] == pytest.approx(2.5)
    assert diag["intel_gdelt_shock_intensity"] == pytest.approx(1.0)
    assert diag["intel_causal_horizon_mode"] == pytest.approx(2.0)

    # I2: audit trace join, including from a fresh service instance.
    traced = service.trace_feature("AAPL", "intel:entity_precision", T)
    assert list(traced) == sorted([ev["8k"].event_id, ev["form4"].event_id])
    fresh = IntelService(store, ontology=DEFAULT_ONTOLOGY)
    assert fresh.trace_feature("AAPL", "intel:entity_precision", T) == traced
    trace = materialized.traces[(AAPL, "intel:entity_precision")]
    assert list(trace.event_ids) == list(traced)
    assert store.events_as_of(T) and all(e.event_id in {s.event_id for s in store.events_as_of(T)} for e in (ev["8k"], ev["form4"]))
    assert service.trace_feature("AAPL", "intel:gpr_shock_z", T) == (ev["gpr"].event_id,)
    assert service.trace_feature("AAPL", "intel:gdelt_shock_intensity", T) == (ev["gdelt"].event_id,)


def test_absent_intel_query_and_snapshot(tmp_path):
    """Absent intel: query emits missing==1.0; snapshot ALWAYS emits the
    7 intel columns (NaN + intel:<field>_missing == 1.0) per SPEC-W3-10 I1,
    and the startup contract treats them as OPTIONAL."""
    fstore = _feature_store(tmp_path)
    _upsert_closes(fstore, ("AAPL",))
    frame = fstore.query_asof(
        entity_ids=["AAPL"], fields=INTEL_FEATURE_FIELDS, as_of=T
    )
    for field in INTEL_FEATURE_FIELDS:
        assert field in frame.columns
        assert frame.loc["AAPL", f"{field}_missing"] == 1.0

    snapshot = fstore.build_interday_snapshot(
        universe=["AAPL"], as_of=T, news_tau=timedelta(days=7)
    )
    assert "news_intensity" in snapshot.frame.columns
    for field in INTEL_FEATURE_FIELDS:
        assert field in snapshot.frame.columns
        # Absent intel is a 0.0 fill AFTER the missing indicator is
        # emitted (same convention as ret_20 etc.): the
        # ``_missing == 1.0`` flag is the structured signal, never the cell.
        assert snapshot.frame.loc["AAPL", field] == 0.0
        assert snapshot.frame.loc["AAPL", f"{field}_missing"] == 1.0
    assert snapshot.lineage["intel_features_present"] == "false"
    assert snapshot.lineage["intel_missing_count"] == str(len(INTEL_FEATURE_FIELDS))

    from src.startup_contract import OPTIONAL_INTERDAY_FEATURE_COLUMNS

    assert set(INTEL_FEATURE_FIELDS) <= set(OPTIONAL_INTERDAY_FEATURE_COLUMNS)


def test_replay_equality_and_no_future_leak(tmp_path):
    service, store = _service_and_store(tmp_path)
    fstore = _feature_store(tmp_path)
    _upsert_closes(fstore, ("AAPL", "MSFT"))
    ev = _sample_events()
    service.ingest([ev["8k"], ev["form4"], ev["gpr"], ev["gdelt"]], as_of=T)
    service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL", "MSFT"], as_of=T
    )
    strategist = _strategist(fstore, tmp_path)

    first = strategist.generate_allocation(as_of=T)
    (tmp_path / "strategist_state.json").unlink()
    second = strategist.generate_allocation(as_of=T)

    assert {s: r.target_weight for s, r in first.rows.items()} == {
        s: r.target_weight for s, r in second.rows.items()
    }
    assert {s: r.expected_return for s, r in first.rows.items()} == {
        s: r.expected_return for s, r in second.rows.items()
    }
    assert first.diagnostics == second.diagnostics

    snapshot_a = fstore.query_asof(
        entity_ids=["AAPL", "MSFT"], fields=INTEL_FEATURE_FIELDS, as_of=T
    )
    # I4: ingest (at a later as_of) an event that was future at T; replay at
    # T must be unchanged.
    service.ingest([ev["future"]], as_of=T + timedelta(days=11))
    assert ev["future"].event_id in {
        e.event_id for e in store.events_as_of(T + timedelta(days=11))
    }
    snapshot_b = fstore.query_asof(
        entity_ids=["AAPL", "MSFT"], fields=INTEL_FEATURE_FIELDS, as_of=T
    )
    pd.testing.assert_frame_equal(snapshot_a.fillna(-999.0), snapshot_b.fillna(-999.0))
    rederived = service.derive_intel_features(symbols=["AAPL", "MSFT"], as_of=T)
    assert rederived.records == service.derive_intel_features(
        symbols=["AAPL", "MSFT"], as_of=T
    ).records


def test_expected_return_neutral_for_missing_intel():
    """I5: intel:*_missing columns apply zero stale penalty to expected_return."""
    raw = pd.Series([0.05, 0.03], index=["A", "B"], dtype="float64")
    base = pd.DataFrame(
        {
            "ret_63_missing": [0.0, 0.0],
            "vol_63_missing": [0.0, 0.0],
        },
        index=["A", "B"],
    )
    with_intel = base.copy()
    for field in INTEL_FEATURE_FIELDS:
        with_intel[field] = [0.0, 0.0]
        with_intel[f"{field}_missing"] = [1.0, 1.0]
    a = InterdayStrategist._finalize_expected_returns(raw.copy(), with_intel)
    b = InterdayStrategist._finalize_expected_returns(raw.copy(), base)
    pd.testing.assert_series_equal(a, b)


def test_present_intel_does_not_change_expected_return():
    """Intel values themselves never enter the expected_return path."""
    raw = pd.Series([0.05, 0.03], index=["A", "B"], dtype="float64")
    with_zeros = pd.DataFrame(
        {f"{field}_missing": [0.0, 0.0] for field in INTEL_FEATURE_FIELDS},
        index=["A", "B"],
    )
    empty = pd.DataFrame(index=["A", "B"])
    a = InterdayStrategist._finalize_expected_returns(raw.copy(), with_zeros)
    b = InterdayStrategist._finalize_expected_returns(raw.copy(), empty)
    pd.testing.assert_series_equal(a, b)


# ---------------------------------------------------------------------------
# 8. Hardening regressions (pre-audit fixes 1-3)
# ---------------------------------------------------------------------------

def test_duplicate_events_chronological_verdicts(tmp_path):
    """Fix 1: the ORIGINAL of two equivalent events passes; the LATER
    duplicate rejects with gate3_duplicate. (With the whole prior list as
    known_events, the earlier event would have been rejected too.)"""
    service, store = _service_and_store(tmp_path)
    original = _event(
        source="sec_8k",
        title="Apple 8-K filing 8.01 announcement",
        event_time=T - timedelta(hours=2),
        raw_extra={"items": ["8.01"], "form": "8-K"},
    )
    duplicate = _event(
        source="sec_8k",
        title="Apple 8-K filing 8.01 announcement",
        event_time=T - timedelta(hours=1),
        raw_extra={"items": ["8.01"], "form": "8-K"},
    )
    # Append both UNFILTERED: ingest itself rejects duplicates, but the
    # store must tolerate two equivalent rows and _passing_events must
    # judge them chronologically (this models legacy/stored rows).
    store.append([original, duplicate])
    assert {e.event_id for e in store.events_as_of(T)} == {
        original.event_id, duplicate.event_id,
    }
    passing, verdicts = service._passing_events(T)
    assert verdicts[original.event_id].passed is True
    dup_verdict = verdicts[duplicate.event_id]
    assert dup_verdict.passed is False
    gate3 = {g.gate: g for g in dup_verdict.gate_results}[3]
    assert gate3.reason == "gate3_duplicate"
    assert gate3.detail["duplicate_of"] == original.event_id

    fstore = _feature_store(tmp_path)
    _upsert_closes(fstore, ("AAPL",))
    service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL"], as_of=T
    )
    frame = fstore.query_asof(
        entity_ids=["AAPL"], fields=INTEL_FEATURE_FIELDS, as_of=T
    )
    # The 8-K is counted exactly once (the duplicate is filtered out).
    assert frame.loc["AAPL", "intel:material_8k_count_5d"] == pytest.approx(1.0)
    assert service.trace_feature("AAPL", "intel:material_8k_count_5d", T) == (
        original.event_id,
    )


def test_gpr_series_path_with_tz_aware_index(tmp_path):
    """Fix 2: >= 252 GPR observations exercise the gpr_shock() primary path;
    already-UTC-aware event times must not raise the tz_localize TypeError."""
    service, _store = _service_and_store(tmp_path)
    n = 255
    events = []
    for i in range(n):
        minutes_ago = 30 * (n - i)  # newest event at T-30min, back ~25d
        value = 100.0 + 0.25 * i
        if i == n - 1:
            value = 450.0  # terminal spike -> large positive z
        events.append(
            _event(
                source="gpr",
                title=f"GPR reading {i}",
                event_time=T - timedelta(minutes=minutes_ago),
                raw_extra={"series": "GPRD", "GPRD": value, "macro": True},
            )
        )
    result = service.ingest(events, as_of=T)
    assert len(result.ingested) == n

    fstore = _feature_store(tmp_path)
    materialized = service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL"], as_of=T
    )
    trace = materialized.traces[("MACRO", "intel:gpr_shock_z")]
    assert len(trace.event_ids) == n
    frame = fstore.query_asof(
        entity_ids=["AAPL"], fields=("intel:gpr_shock_z",), as_of=T
    )
    z = float(frame.loc["AAPL", "intel:gpr_shock_z"])
    assert math.isfinite(z) and z > 2.0


def test_resolve_symbol_accepts_canonical_entity_id(tmp_path):
    """Fix 3: callers may pass canonical entity ids as well as tickers."""
    service, _store = _service_and_store(tmp_path)
    assert service._resolve_symbol("AAPL") == AAPL
    assert service._resolve_symbol(AAPL) == AAPL
    assert service._resolve_symbol("MACRO") == "MACRO"
    assert service._resolve_symbol("NOPE") is None

    ev = _sample_events()
    service.ingest([ev["8k"]], as_of=T)
    fstore = _feature_store(tmp_path)
    service.materialize_intel_features(
        feature_store=fstore, symbols=[AAPL], as_of=T
    )
    frame = fstore.query_asof(
        entity_ids=[AAPL], fields=INTEL_FEATURE_FIELDS, as_of=T
    )
    assert frame.loc[AAPL, "intel:material_8k_count_5d"] == pytest.approx(1.0)
    assert frame.loc[AAPL, "intel:material_8k_count_5d_missing"] == 0.0


# ---------------------------------------------------------------------------
# 9. Sonnet 5.5 probes: HIGH-1 (empty-window expiry) + HIGH-2 (materialize order)
# ---------------------------------------------------------------------------

_FIELD = "intel:material_8k_count_5d"


def _probe_8k_events() -> tuple[IntelEvent, IntelEvent]:
    older = _event(
        source="sec_8k",
        title="Apple 8-K filing 8.01 older",
        event_time=T - timedelta(days=4),
        raw_extra={"items": ["8.01"], "form": "8-K"},
    )
    newer = _event(
        source="sec_8k",
        title="Apple 8-K filing 8.01 newer",
        event_time=T - timedelta(days=1),
        raw_extra={"items": ["8.01"], "form": "8-K"},
    )
    return older, newer


def _probe_assert(
    fstore: PointInTimeFeatureStore,
    *,
    as_of: datetime,
    expected_count: float | None,
) -> None:
    frame = fstore.query_asof(
        entity_ids=["AAPL"], fields=(_FIELD,), as_of=as_of
    )
    indicator = f"{_FIELD}_missing"
    if expected_count is None:
        assert pd.isna(frame.loc["AAPL", _FIELD])
        assert frame.loc["AAPL", indicator] == 1.0
    else:
        assert frame.loc["AAPL", _FIELD] == pytest.approx(expected_count)
        assert frame.loc["AAPL", indicator] == 0.0

    snapshot = fstore.build_interday_snapshot(
        universe=["AAPL"], as_of=as_of, news_tau=timedelta(days=7)
    )
    if expected_count is None:
        assert snapshot.frame.loc["AAPL", _FIELD] == 0.0  # NaN -> 0.0 fill
        assert snapshot.frame.loc["AAPL", indicator] == 1.0
    else:
        assert snapshot.frame.loc["AAPL", _FIELD] == pytest.approx(expected_count)
        assert snapshot.frame.loc["AAPL", indicator] == 0.0


def test_probe1_window_expiry_and_replay_stability(tmp_path):
    """HIGH-1: stamped at as_of + tombstones + read-side TTL.

    Materialize at T, T+2d, T+3.5d, T+10d; the 5d window count must track
    2 -> 1 -> 1 -> absent, a non-rematerialized T+60d query must STILL
    expire (TTL), and re-querying T after later materializations must
    still return 2.0 (no leak from the future)."""
    service, _store = _service_and_store(tmp_path)
    older, newer = _probe_8k_events()
    service.ingest([older, newer], as_of=T)
    fstore = _feature_store(tmp_path)
    _upsert_closes(fstore, ("AAPL",))

    service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL"], as_of=T
    )
    _probe_assert(fstore, as_of=T, expected_count=2.0)

    service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL"], as_of=T + timedelta(days=2)
    )
    _probe_assert(fstore, as_of=T + timedelta(days=2), expected_count=1.0)

    service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL"], as_of=T + timedelta(days=3.5)
    )
    _probe_assert(fstore, as_of=T + timedelta(days=3.5), expected_count=1.0)

    service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL"], as_of=T + timedelta(days=10)
    )
    _probe_assert(fstore, as_of=T + timedelta(days=10), expected_count=None)

    # No re-materialization at T+60d: read-side TTL still expires it.
    _probe_assert(fstore, as_of=T + timedelta(days=60), expected_count=None)

    # Replay at T is untouched by all later materializations.
    _probe_assert(fstore, as_of=T, expected_count=2.0)


def test_probe2_materialization_order_independence(tmp_path):
    """HIGH-2: as_of stamping makes materialize order irrelevant (I3/I4).

    Store A materializes T then T+3d; Store B materializes T+3d then T.
    Both must return identical novelty_weighted_count at as_of=T and
    as_of=T+3d, in query_asof and build_interday_snapshot."""
    service, _store = _service_and_store(tmp_path)
    event = _event(
        source="sec_8k",
        title="Apple 8-K filing 8.01 announcement",
        event_time=T - timedelta(days=1),
        raw_extra={"items": ["8.01"], "form": "8-K"},
    )
    service.ingest([event], as_of=T)

    store_a = _feature_store(tmp_path / "a")
    store_b = _feature_store(tmp_path / "b")
    _upsert_closes(store_a, ("AAPL",))
    _upsert_closes(store_b, ("AAPL",))

    service.materialize_intel_features(feature_store=store_a, symbols=["AAPL"], as_of=T)
    service.materialize_intel_features(
        feature_store=store_a, symbols=["AAPL"], as_of=T + timedelta(days=3)
    )
    service.materialize_intel_features(
        feature_store=store_b, symbols=["AAPL"], as_of=T + timedelta(days=3)
    )
    service.materialize_intel_features(feature_store=store_b, symbols=["AAPL"], as_of=T)

    field = "intel:novelty_weighted_count"
    expected_t = 0.8 * math.exp(-1.0 / 7.0)
    expected_t3 = 0.8 * math.exp(-4.0 / 7.0)
    for store in (store_a, store_b):
        frame_t = store.query_asof(entity_ids=["AAPL"], fields=(field,), as_of=T)
        frame_t3 = store.query_asof(
            entity_ids=["AAPL"], fields=(field,), as_of=T + timedelta(days=3)
        )
        assert frame_t.loc["AAPL", field] == pytest.approx(expected_t)
        assert frame_t3.loc["AAPL", field] == pytest.approx(expected_t3)

    snap_t = store_a.build_interday_snapshot(
        universe=["AAPL"], as_of=T, news_tau=timedelta(days=7)
    )
    snap_t_b = store_b.build_interday_snapshot(
        universe=["AAPL"], as_of=T, news_tau=timedelta(days=7)
    )
    assert snap_t.frame.loc["AAPL", field] == pytest.approx(expected_t)
    assert snap_t_b.frame.loc["AAPL", field] == pytest.approx(expected_t)

    snap_t3 = store_a.build_interday_snapshot(
        universe=["AAPL"], as_of=T + timedelta(days=3), news_tau=timedelta(days=7)
    )
    assert snap_t3.frame.loc["AAPL", field] == pytest.approx(expected_t3)


def test_disk_round_trip_preserves_absence_tombstones(tmp_path):
    """save_to_disk + load_from_disk must preserve present values AND
    value=None absence tombstones (structured missingness survives restart)."""
    service, _store = _service_and_store(tmp_path)
    older, newer = _probe_8k_events()
    service.ingest([older, newer], as_of=T)
    fstore = _feature_store(tmp_path)
    _upsert_closes(fstore, ("AAPL",))
    # At T+10d the 8-K window is empty -> tombstone is materialized.
    service.materialize_intel_features(
        feature_store=fstore, symbols=["AAPL"], as_of=T + timedelta(days=10)
    )
    assert fstore.save_to_disk() > 0

    reloaded = PointInTimeFeatureStore(storage_path=str(tmp_path / "pit"))
    assert reloaded.load_from_disk() > 0

    tombstones = [
        rec
        for rec in reloaded._by_key.values()
        if rec.field == _FIELD and rec.value is None
    ]
    assert tombstones, "absence tombstones must survive the disk round-trip"

    _probe_assert(reloaded, as_of=T + timedelta(days=10), expected_count=None)
    _probe_assert(reloaded, as_of=T + timedelta(days=60), expected_count=None)
