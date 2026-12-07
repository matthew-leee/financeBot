"""Offline tests for SPEC-W7-06j: V16 dashboard & tournament scorecard full audit fixes."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import dashboard_v16
from ops.offensive_tournament import build_scorecard, collect_ledger, discover_ledgers
from src.dashboard_v16_data import (
    _load_market_data_freshness,
    _summarize_portfolio,
    load_v16_dashboard_snapshot,
)


def _create_llm_ledger(path: Path, rows: list[tuple[str, str, str]]) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE budget_days (day TEXT PRIMARY KEY, limit_usd TEXT, spent_usd TEXT, reserved_usd TEXT, updated_at TEXT)"
    )
    for day, limit_usd, spent_usd in rows:
        conn.execute(
            "INSERT INTO budget_days (day, limit_usd, spent_usd, reserved_usd, updated_at) VALUES (?, ?, ?, '0', ?)",
            (day, limit_usd, spent_usd, f"{day}T12:00:00+00:00"),
        )
    conn.commit()
    conn.close()


def _create_account_ledger(path: Path, tx_count: int) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE activities (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY)")
    for idx in range(tx_count):
        conn.execute("INSERT INTO activities (id) VALUES (?)", (idx + 1,))
        conn.execute("INSERT INTO transactions (id) VALUES (?)", (idx + 1,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# 1. Ledger discovery: llm_budget_ledger.db, system1_budget_ledger.db, scoped paper ledger
# ---------------------------------------------------------------------------


def test_discover_ledgers_prefers_live_filenames_and_falls_back_to_legacy(tmp_path: Path):
    models = tmp_path / "models"
    models.mkdir()

    # Empty dir -> legacy defaults preserved
    by_key = dict(discover_ledgers(models))
    assert by_key["llm_budget"].name == "llm_budget.db"
    assert by_key["system1_budget"].name == "system1_budget.db"
    assert by_key["account_ledger_paper"].name == "account_ledger.paper.db"

    # Real live filenames present -> preferred over missing/empty defaults
    today = datetime.now(timezone.utc).date().isoformat()
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    _create_llm_ledger(
        models / "llm_budget_ledger.db",
        [(yesterday, "0.50", "0.0100"), (today, "0.50", "0.0077")],
    )
    _create_llm_ledger(
        models / "system1_budget_ledger.db",
        [(today, "0.10", "0.0005")],
    )
    _create_account_ledger(models / "account_ledger.paper.db", tx_count=0)
    _create_account_ledger(models / "account_ledger.paper-df8b33c8.db", tx_count=42)

    by_key2 = dict(discover_ledgers(models))
    assert by_key2["llm_budget"].name == "llm_budget_ledger.db"
    assert by_key2["system1_budget"].name == "system1_budget_ledger.db"
    assert by_key2["account_ledger_paper"].name == "account_ledger.paper-df8b33c8.db"

    scorecard = build_scorecard(models)
    led_map = {led.key: led for led in scorecard.ledgers}
    assert led_map["llm_budget"].status == "ok"
    assert led_map["system1_budget"].status == "ok"
    assert led_map["account_ledger_paper"].status == "ok"
    assert led_map["account_ledger_paper"].table_counts["transactions"] == 42
    assert scorecard.c_intel_usd == pytest.approx(0.0182)

    snap = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap.c_intel_today_usd == pytest.approx(0.0082)
    assert snap.c_intel_daily_cap_usd == pytest.approx(0.60)


def test_collect_ledger_today_spend_zero_when_latest_row_is_yesterday(tmp_path: Path):
    models = tmp_path / "models"
    models.mkdir()
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    _create_llm_ledger(models / "llm_budget_ledger.db", [(yesterday, "0.50", "0.1234")])
    st = collect_ledger("llm_budget", models / "llm_budget_ledger.db")
    assert st.extra["latest_budget_day"] == yesterday
    assert st.extra["latest_day_spent_usd"] == pytest.approx(0.1234)
    assert st.extra["daily_limit_usd"] == pytest.approx(0.50)

    snap = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert snap.c_intel_today_usd == pytest.approx(0.0)
    assert snap.c_intel_usd == pytest.approx(0.1234)
    assert snap.c_intel_daily_cap_usd == pytest.approx(0.50)


# ---------------------------------------------------------------------------
# 2. Portfolio dust/closed filter
# ---------------------------------------------------------------------------


def test_summarize_portfolio_filters_zero_and_dust_positions():
    doc = {
        "fifo": {
            "MA": [],
            "AAPL": [[2e-6, 347.0]],
            "META": [[1.7455, 628.5]],
            "SPY": [[2.0, 600.0]],
        }
    }
    positions, _cash, _equity = _summarize_portfolio(doc)
    symbols = [p["symbol"] for p in positions]
    assert symbols == ["META", "SPY"]
    assert positions[0]["quantity"] == pytest.approx(1.7455)


# ---------------------------------------------------------------------------
# 3. Full PM question lookup beyond 50-line blind_log_tail cap
# ---------------------------------------------------------------------------


def test_blind_log_resolves_questions_older_than_50_line_tail(tmp_path: Path):
    models = tmp_path / "models"
    models.mkdir()
    lines = []
    for idx in range(70):
        lines.append(
            json.dumps(
                {
                    "entry_type": "blind_estimate",
                    "market": {
                        "market_id": f"m-{idx}",
                        "question": f"Will event #{idx} resolve YES?",
                    },
                    "estimate": {"probability": 0.5, "lower_bound": 0.4, "odds_seen": False},
                }
            )
        )
    (models / "polymarket_blind_log.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    snap = load_v16_dashboard_snapshot(tmp_path, check_systemd=False)
    assert len(snap.blind_log_tail) == 50
    assert len(snap.pm_market_questions) == 70
    assert snap.pm_market_questions["m-0"] == "Will event #0 resolve YES?"
    assert snap.pm_market_questions["m-69"] == "Will event #69 resolve YES?"


# ---------------------------------------------------------------------------
# 4. True elapsed market-data age + closed-market no-false-alarm
# ---------------------------------------------------------------------------


def test_market_data_freshness_sums_age_and_handles_closed_market(tmp_path: Path):
    models = tmp_path / "models"
    models.mkdir()
    now = datetime(2026, 12, 7, 21, 0, 0, tzinfo=timezone.utc)

    # Snapshot written 800s ago with freshest_age_seconds=800 -> true age 1600s (> 900s => stale!)
    (models / "live_market_snapshot.json").write_text(
        json.dumps(
            {
                "updated_at": (now - timedelta(seconds=800)).isoformat(),
                "market_open": True,
                "symbol_count": 5,
                "fresh_count": 5,
                "freshest_age_seconds": 800.0,
            }
        ),
        encoding="utf-8",
    )
    res_stale = _load_market_data_freshness(tmp_path, models, now=now)
    assert res_stale["age_seconds"] == pytest.approx(1600.0)
    assert res_stale["fresh"] is False

    # Overnight/weekend (market_open=False), snapshot refreshed 30s ago -> fresh (no false alarm)
    (models / "live_market_snapshot.json").write_text(
        json.dumps(
            {
                "updated_at": (now - timedelta(seconds=30)).isoformat(),
                "market_open": False,
                "symbol_count": 5,
                "fresh_count": 0,
                "freshest_age_seconds": 50000.0,
            }
        ),
        encoding="utf-8",
    )
    res_closed_ok = _load_market_data_freshness(tmp_path, models, now=now)
    assert res_closed_ok["fresh"] is True
    assert res_closed_ok["age_seconds"] == pytest.approx(30.0)

    # Overnight/weekend (market_open=False), bot stopped updating 2000s ago -> stale (real alarm!)
    (models / "live_market_snapshot.json").write_text(
        json.dumps(
            {
                "updated_at": (now - timedelta(seconds=2000)).isoformat(),
                "market_open": False,
                "symbol_count": 5,
                "fresh_count": 0,
                "freshest_age_seconds": 50000.0,
            }
        ),
        encoding="utf-8",
    )
    res_closed_dead = _load_market_data_freshness(tmp_path, models, now=now)
    assert res_closed_dead["fresh"] is False


# ---------------------------------------------------------------------------
# 5. Precise sub-dollar USD & fractional stock qty formatting
# ---------------------------------------------------------------------------


def test_precise_usd_and_qty_formatting():
    assert dashboard_v16._format_usd_precise(0.00767) == "$0.0077"
    assert dashboard_v16._format_usd_precise(-0.0108) == "-$0.0108"
    assert dashboard_v16._format_usd_precise(0.0) == "$0.00"
    assert dashboard_v16._format_usd_precise(12.345) == "$12.35"
    assert dashboard_v16._format_qty(1.745574) == "1.7456"
    assert dashboard_v16._format_qty(10.0) == "10"
