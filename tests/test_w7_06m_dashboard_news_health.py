"""Tests for SPEC-W7-06m — V16 Dashboard Live News Query Pipeline Health Indicator."""

from __future__ import annotations

import ast
import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import dashboard_v16 as ui_mod
import src.dashboard_v16_data as data_mod
from src.dashboard_v16_data import (
    DEFAULT_SYSTEMD_UNITS,
    NEWS_PIPELINE_FRESH_MAX_SECONDS,
    ONESHOT_SYSTEMD_UNITS,
    build_operational_alerts,
    get_systemd_statuses,
    load_v16_dashboard_snapshot,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_UTC = timezone.utc


def _seed_healthy_news_tree(base: Path, *, now: datetime, age_seconds: float = 120.0) -> None:
    models = base / "models"
    fs_dir = base / "data" / "feature_store"
    models.mkdir(parents=True, exist_ok=True)
    fs_dir.mkdir(parents=True, exist_ok=True)

    updated = (now - timedelta(seconds=age_seconds)).isoformat()
    (models / "live_news_status.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "updated_at": updated,
                "healthy": True,
                "total_headlines_stored": 81,
                "new_headlines_this_run": 14,
                "latest_headline_ts": updated,
                "counts": {
                    "gdelt": 12,
                    "alpaca_news": 50,
                    "sec_8k": 9,
                    "gpr": 90,
                    "fred": 1045,
                    "policy_rss": 9,
                    "intel_events_ingested": 22,
                    "intel_events_rejected": 1,
                },
                "errors": [],
            }
        ),
        encoding="utf-8",
    )
    (fs_dir / "news.jsonl").write_text(
        json.dumps({"event_id": "gdelt:1", "source": "gdelt:context_v2"}) + "\n",
        encoding="utf-8",
    )
    (fs_dir / "live_headlines.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "gdelt:1",
                        "source": "gdelt:context_v2",
                        "title": "Federal Reserve signals steady rates ahead of meeting",
                        "symbols": [],
                        "timestamp": updated,
                        "url": "https://example.com/1",
                    }
                ),
                json.dumps(
                    {
                        "id": "alpaca:2",
                        "source": "alpaca_news:benzinga",
                        "title": "Apple expands AI chip partnership",
                        "symbols": ["AAPL"],
                        "timestamp": (now - timedelta(minutes=5)).isoformat(),
                        "url": "https://example.com/2",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (models / "pm_ai_estimates_cache.json").write_text(
        json.dumps({"m1": {"probability": 0.62}, "m2": {"probability": 0.34}}),
        encoding="utf-8",
    )
    db_path = models / "intel_store.db"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE events (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE rejected (id TEXT PRIMARY KEY)")
    conn.executemany("INSERT INTO events VALUES (?)", [(f"e{i}",) for i in range(22)])
    conn.execute("INSERT INTO rejected VALUES ('r1')")
    conn.commit()
    conn.close()


def test_healthy_news_pipeline_loads_read_only_with_zero_alerts(tmp_path: Path) -> None:
    now = datetime.now(_UTC)
    _seed_healthy_news_tree(tmp_path, now=now, age_seconds=120.0)
    before_files = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))

    snap = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)

    after_files = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert before_files == after_files  # strictly read-only, zero files created

    assert snap.news_pipeline_status == "ok"
    assert snap.news_pipeline_healthy is True
    assert snap.news_pipeline_fresh is True
    assert snap.news_pipeline_age_seconds is not None
    assert snap.news_pipeline_age_seconds < NEWS_PIPELINE_FRESH_MAX_SECONDS
    assert snap.news_pipeline_total_headlines == 81
    assert snap.news_pipeline_new_headlines == 14
    assert snap.news_pipeline_counts["gdelt"] == 12
    assert snap.news_pipeline_counts["alpaca_news"] == 50
    assert snap.news_pipeline_errors == ()
    assert snap.news_pipeline_pm_ai_cached == 2
    assert snap.news_jsonl_bytes > 0
    assert snap.live_headlines_bytes > 0
    assert snap.intel_store_status == "ok"
    assert snap.intel_store_events_count == 22
    assert snap.intel_store_rejected_count == 1
    assert len(snap.news_pipeline_recent_headlines) == 2
    assert snap.operational_alerts == ()

    as_dict = snap.to_dict()
    assert as_dict["news_pipeline_healthy"] is True
    assert as_dict["intel_store_events_count"] == 22

    label, sub, color, _tip = ui_mod._news_pipeline_badge_state(snap)
    assert label == "HEALTHY"
    assert "GDELT 12" in sub and "Alpaca 50" in sub
    assert color == ui_mod.PALETTE["green"]


def test_stale_unhealthy_empty_corrupt_and_missing_news_pipeline_fail_closed(tmp_path: Path) -> None:
    now = datetime.now(_UTC)

    # 1. Missing files -> fail closed (missing, healthy=False)
    snap_missing = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_missing.news_pipeline_status == "missing"
    assert snap_missing.news_pipeline_healthy is False
    assert snap_missing.intel_store_status == "missing"
    label, _, color, _ = ui_mod._news_pipeline_badge_state(snap_missing)
    assert label == "MISSING" and color == ui_mod.PALETTE["red"]

    # 2. Stale (>30 min) -> healthy=False, fresh=False, warning alert raised
    _seed_healthy_news_tree(tmp_path, now=now, age_seconds=3600.0)
    snap_stale = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_stale.news_pipeline_status == "ok"
    assert snap_stale.news_pipeline_fresh is False
    assert snap_stale.news_pipeline_healthy is False
    stale_codes = {a["code"] for a in snap_stale.operational_alerts}
    assert "news_pipeline_stale" in stale_codes
    label, _, color, _ = ui_mod._news_pipeline_badge_state(snap_stale)
    assert label == "STALE" and color == ui_mod.PALETTE["orange"]

    # 3. Raw healthy=False -> critical news_pipeline_unhealthy alert
    _seed_healthy_news_tree(tmp_path, now=now, age_seconds=60.0)
    doc = json.loads((tmp_path / "models" / "live_news_status.json").read_text(encoding="utf-8"))
    doc["healthy"] = False
    doc["counts"]["gdelt"] = 0
    doc["errors"] = ["gdelt(Federal Reserve): HTTP 429"]
    (tmp_path / "models" / "live_news_status.json").write_text(json.dumps(doc), encoding="utf-8")
    snap_bad = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_bad.news_pipeline_healthy is False
    bad_alerts = {a["code"]: a for a in snap_bad.operational_alerts}
    assert "news_pipeline_unhealthy" in bad_alerts
    assert bad_alerts["news_pipeline_unhealthy"]["severity"] == "critical"
    assert "HTTP 429" in bad_alerts["news_pipeline_unhealthy"]["detail"]
    label, _, color, _ = ui_mod._news_pipeline_badge_state(snap_bad)
    assert label == "UNHEALTHY" and color == ui_mod.PALETTE["red"]

    # 4. 0-byte news.jsonl -> healthy=False + critical news_store_empty alert
    _seed_healthy_news_tree(tmp_path, now=now, age_seconds=60.0)
    (tmp_path / "data" / "feature_store" / "news.jsonl").write_text("", encoding="utf-8")
    snap_empty = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_empty.news_pipeline_healthy is False
    assert snap_empty.news_jsonl_bytes == 0
    assert "news_store_empty" in {a["code"] for a in snap_empty.operational_alerts}
    label, _, color, _ = ui_mod._news_pipeline_badge_state(snap_empty)
    assert label == "EMPTY STORE" and color == ui_mod.PALETTE["red"]

    # 5. Corrupt live_news_status.json -> critical news_pipeline_corrupt alert
    (tmp_path / "models" / "live_news_status.json").write_text("{corrupt", encoding="utf-8")
    snap_corrupt = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap_corrupt.news_pipeline_status == "corrupt"
    assert snap_corrupt.news_pipeline_healthy is False
    assert "news_pipeline_corrupt" in {a["code"] for a in snap_corrupt.operational_alerts}
    label, _, color, _ = ui_mod._news_pipeline_badge_state(snap_corrupt)
    assert label == "CORRUPT" and color == ui_mod.PALETTE["red"]

    # 6. Healthy=True but non-empty errors -> warning news_pipeline_errors alert surfaces
    _seed_healthy_news_tree(tmp_path, now=now, age_seconds=60.0)
    doc_warn = json.loads((tmp_path / "models" / "live_news_status.json").read_text(encoding="utf-8"))
    doc_warn["errors"] = ["fred(DGS2): timeout"]
    (tmp_path / "models" / "live_news_status.json").write_text(json.dumps(doc_warn), encoding="utf-8")
    snap_warn = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    warn_alerts = {a["code"]: a for a in snap_warn.operational_alerts}
    assert "news_pipeline_errors" in warn_alerts
    assert warn_alerts["news_pipeline_errors"]["severity"] == "warning"


def test_collector_skips_existing_immutable_event_ids_on_repeat_runs(tmp_path: Path) -> None:
    from ops.intel_collector import collect_live_intel
    from src.data import PointInTimeRecord
    from src.intel.connectors.alpaca_news import AlpacaNewsFetchResult, AlpacaNewsItem
    from src.intel.connectors.gdelt import GdeltFetchResult
    from src.intel.connectors.gpr import GprFetchResult, GprObservation
    from src.intel.connectors.sec_edgar import SecFetchResult
    from src.intel.models import IntelEvent, compute_content_hash, compute_event_id
    from src.news import NewsItem

    t1 = datetime(2026, 12, 8, 2, 0, 0, tzinfo=_UTC)
    t2 = datetime(2026, 12, 8, 2, 10, 0, tzinfo=_UTC)
    avail_ts = t1 - timedelta(minutes=5)
    shared_eid = compute_event_id("gdelt", "rev-1", avail_ts)

    def _make_ev(retrieved_at: datetime) -> IntelEvent:
        raw = {
            "title": "Fed holds steady",
            "taxonomy": ["monetary_policy"],
            "domain": "econotimes.com",
            "article_url": "https://econotimes.com/1",
            "gdelt_endpoint": "context_v2",
        }
        return IntelEvent(
            event_id=shared_eid,
            source="gdelt",
            source_version="1.0.0",
            event_time=t1 - timedelta(minutes=15),
            available_at=avail_ts,
            retrieved_at=retrieved_at,
            entity_ids=(),
            title="Fed holds steady",
            body="FOMC holds.",
            url=None,
            content_hash=compute_content_hash(raw),
            revision_id="rev-1",
            raw=raw,
            ontology_version="1.0.0",
            filter_version="4g-pending",
        )

    alp = AlpacaNewsItem(
        news_id="n1",
        headline="AAPL updates guidance",
        summary="Summary",
        source="benzinga",
        author="Desk",
        url="https://example.com/n1",
        symbols=("AAPL",),
        created_at=t1 - timedelta(minutes=5),
        updated_at=t1 - timedelta(minutes=5),
    )
    gpr = GprObservation(
        series="GPRD",
        event_time=t1 - timedelta(days=1),
        value=110.0,
        available_at=t1,
        revision_id="g1",
        source_url="https://example.com/gpr.xls",
    )

    class _FakeFred:
        def fetch_series(self, **kwargs: object) -> list[PointInTimeRecord]:
            return []

    st1 = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=t1,
        gdelt_fetcher=lambda **kw: GdeltFetchResult(events=(_make_ev(t1),), errors=()),
        alpaca_fetcher=lambda **kw: AlpacaNewsFetchResult(items=(alp,), errors=()),
        sec_fetcher=lambda **kw: SecFetchResult(events=(), errors=()),
        gpr_fetcher=lambda **kw: GprFetchResult(observations=(gpr,), events=(), errors=()),
        fred_connector=_FakeFred(),
        policy_fetcher=lambda **kw: [NewsItem(source="federalreserve", title="Fed release", published=t1, link="https://fed.gov/1")],
        sleeper=lambda _: None,
    )
    assert st1["healthy"] is True and st1["errors"] == []

    # Repeat run 10 minutes later with the same event_id but newer retrieved_at -> zero conflict errors!
    st2 = collect_live_intel(
        feature_store_dir=tmp_path / "fs",
        models_dir=tmp_path / "models",
        symbols=["AAPL"],
        gdelt_queries=("Federal Reserve",),
        now=t2,
        gdelt_fetcher=lambda **kw: GdeltFetchResult(events=(_make_ev(t2),), errors=()),
        alpaca_fetcher=lambda **kw: AlpacaNewsFetchResult(items=(alp,), errors=()),
        sec_fetcher=lambda **kw: SecFetchResult(events=(), errors=()),
        gpr_fetcher=lambda **kw: GprFetchResult(observations=(gpr,), events=(), errors=()),
        fred_connector=_FakeFred(),
        policy_fetcher=lambda **kw: [NewsItem(source="federalreserve", title="Fed release", published=t1, link="https://fed.gov/1")],
        sleeper=lambda _: None,
    )
    assert st2["healthy"] is True
    assert st2["errors"] == []


def test_intel_systemd_units_classified_and_alerted(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "financebot-intel.timer" in DEFAULT_SYSTEMD_UNITS
    assert "financebot-intel.service" in DEFAULT_SYSTEMD_UNITS
    assert "financebot-intel.service" in ONESHOT_SYSTEMD_UNITS
    assert "financebot-intel.timer" not in ONESHOT_SYSTEMD_UNITS
    assert "financebot-intel.timer" in ui_mod._SYSTEMD_EXPLAINERS
    assert "financebot-intel.service" in ui_mod._SYSTEMD_EXPLAINERS

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        unit = cmd[2]
        if unit == "financebot-intel.timer":
            return subprocess.CompletedProcess(cmd, 0, stdout="inactive\n", stderr="")
        if unit == "financebot-intel.service":
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="ActiveState=failed\nResult=exit-code\nExecMainStatus=1\n",
                stderr="",
            )
        if unit in ONESHOT_SYSTEMD_UNITS:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="ActiveState=inactive\nResult=success\nExecMainStatus=0\n",
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")

    monkeypatch.setattr(data_mod.subprocess, "run", _fake_run)
    statuses = get_systemd_statuses(DEFAULT_SYSTEMD_UNITS)
    assert statuses["financebot-intel.timer"] == "inactive"
    assert statuses["financebot-intel.service"] == "failed"

    alerts = build_operational_alerts(
        systemd_statuses=statuses,
        check_systemd=True,
        risk_state_name="NORMAL",
        market_data={"status": "ok", "fresh": True, "age_seconds": 10.0},
        last_cycle_venue_errors={},
        news_pipeline={"status": "missing"},
    )
    codes = {a["code"] for a in alerts}
    assert {"intel_timer_not_active", "intel_collector_failed", "news_pipeline_missing"}.issubset(codes)


def test_dashboard_remains_strictly_read_only_ast_guard() -> None:
    forbidden = ("submit_order", "place_order", "cancel_order", "write_text", "write_bytes")
    for rel in ("src/dashboard_v16_data.py", "dashboard_v16.py"):
        src_path = _REPO_ROOT / rel
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                for tok in forbidden:
                    assert tok not in node.attr.lower(), f"Forbidden {tok} in {rel}"
            elif isinstance(node, ast.Name):
                for tok in forbidden:
                    assert tok not in node.id.lower(), f"Forbidden {tok} in {rel}"
