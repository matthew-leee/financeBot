"""SPEC-W7-06g offline tests: V16 read-only command center.

100% offline: every fixture lives under ``tmp_path``; no test touches the
network, no test leaves ``*.db`` artifacts in the repository tree, and no
snapshot may create files (all SQLite reads are strictly read-only).
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from src.dashboard_v16_data import (
    compute_engine_progress,
    get_systemd_statuses,
    load_v16_dashboard_snapshot,
    resolve_dashboard_dir,
    simulate_capital_allocation,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = PROJECT_ROOT / "src" / "dashboard_v16_data.py"
UI_PATH = PROJECT_ROOT / "dashboard_v16.py"
SERVICE_PATH = PROJECT_ROOT / "deploy" / "financebot-dashboard.service"


def _models_dir(base: Path) -> Path:
    models = base / "models"
    models.mkdir(parents=True, exist_ok=True)
    return models


def _file_inventory(base: Path) -> list[str]:
    return sorted(
        str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()
    )


def _digest(path: Path) -> tuple[int, str]:
    return path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()


def _create_hl_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE hl_sleeve_state (
                sleeve TEXT PRIMARY KEY,
                live_eligible INTEGER NOT NULL,
                live_weight REAL NOT NULL,
                capital_usd REAL NOT NULL,
                realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                fees_usd REAL NOT NULL DEFAULT 0.0,
                funding_usd REAL NOT NULL DEFAULT 0.0,
                max_drawdown_pct REAL NOT NULL DEFAULT 0.0,
                round_trips INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE hl_positions (
                position_id TEXT PRIMARY KEY,
                sleeve TEXT NOT NULL,
                coin TEXT NOT NULL,
                side TEXT NOT NULL,
                status TEXT NOT NULL,
                live_eligible INTEGER NOT NULL,
                entry_ts TEXT NOT NULL,
                exit_ts TEXT,
                entry_price REAL NOT NULL,
                exit_price REAL,
                quantity REAL NOT NULL,
                notional_usd REAL NOT NULL,
                leverage REAL NOT NULL,
                margin_mode TEXT NOT NULL,
                entry_fee_bps REAL NOT NULL,
                exit_fee_bps REAL,
                fee_usd REAL NOT NULL DEFAULT 0.0,
                funding_usd REAL NOT NULL DEFAULT 0.0,
                gross_pnl_usd REAL NOT NULL DEFAULT 0.0,
                net_pnl_usd REAL NOT NULL DEFAULT 0.0,
                exit_reason TEXT,
                meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE hl_equity_curve (
                sleeve TEXT NOT NULL,
                ts TEXT NOT NULL,
                equity_usd REAL NOT NULL,
                realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
                drawdown_pct REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (sleeve, ts)
            );
            CREATE TABLE hl_sleeve_telemetry (
                ts TEXT NOT NULL,
                sleeve TEXT NOT NULL,
                metric TEXT NOT NULL,
                value REAL NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (ts, sleeve, metric)
            );
            """
        )
        conn.execute(
            "INSERT INTO hl_sleeve_state VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("2A", 1, 0.5, 500.0, 7.5, 1.0, 2.0, 3.0, 0.02, 3, "2026-12-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO hl_sleeve_state VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("2B", 1, 0.5, 500.0, -2.0, 0.5, 1.0, 0.0, 0.03, 2, "2026-12-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO hl_positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "p1", "2A", "BTC", "LONG", "OPEN", 1, "2026-12-01T00:00:00+00:00",
                None, 60000.0, None, 0.01, 600.0, 2.0, "isolated", 1.5, None,
                0.09, 0.0, 0.0, 0.0, None, "{}",
            ),
        )
        conn.execute(
            "INSERT INTO hl_positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "p2", "2B", "ETH", "LONG", "CLOSED", 1, "2026-11-01T00:00:00+00:00",
                "2026-11-05T00:00:00+00:00", 3000.0, 3100.0, 0.1, 300.0, 1.5,
                "isolated", 1.5, 4.5, 0.45, 0.0, 10.0, 9.55, "stop", "{}",
            ),
        )
        conn.execute(
            "INSERT INTO hl_equity_curve VALUES (?,?,?,?,?,?)",
            ("2A", "2026-12-01T00:00:00+00:00", 507.5, 7.5, 0.0, 0.02),
        )
        conn.execute(
            "INSERT INTO hl_equity_curve VALUES (?,?,?,?,?,?)",
            ("2B", "2026-12-01T00:00:00+00:00", 498.0, -2.0, 0.0, 0.03),
        )
        conn.execute(
            "INSERT INTO hl_sleeve_telemetry VALUES (?,?,?,?,?)",
            ("2026-12-01T00:00:00+00:00", "2A", "funding_ema_72h_apr", 0.20, "{}"),
        )
        conn.commit()
    finally:
        conn.close()


def _create_pm_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE _positions (position_id TEXT PRIMARY KEY, market_id TEXT NOT NULL,"
            " side TEXT NOT NULL, contracts REAL NOT NULL, notional_usd REAL NOT NULL,"
            " entry_vwap REAL NOT NULL, market_prob_at_entry REAL NOT NULL,"
            " fee_paid_usd REAL NOT NULL, buffer_usd REAL NOT NULL,"
            " intel_cost_usd REAL NOT NULL, opened_at TEXT NOT NULL,"
            " cluster_id TEXT NOT NULL, blind_estimate_id TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO _positions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "pos1", "m1", "YES", 100.0, 35.0, 0.35, 0.40, 0.05, 0.0, 0.01,
                "2026-12-01T00:00:00+00:00", "c1", "est1",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _create_scoring_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE scores (market_id TEXT NOT NULL, model_prob REAL NOT NULL,"
            " market_prob_at_entry REAL NOT NULL, outcome INTEGER NOT NULL,"
            " brier_model REAL NOT NULL, brier_market REAL NOT NULL,"
            " log_loss_model REAL NOT NULL, log_loss_market REAL NOT NULL,"
            " brier_skill REAL NOT NULL, paper_pnl REAL NOT NULL, fees REAL NOT NULL,"
            " intel_cost REAL NOT NULL, resolved_at TEXT NOT NULL,"
            " score_version TEXT NOT NULL, side TEXT NOT NULL,"
            " PRIMARY KEY (market_id, score_version))"
        )
        conn.execute(
            "INSERT INTO scores VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "m1", 0.8, 0.4, 1, 0.04, 0.24, 0.2, 0.9, 0.2, 29.0, 0.5, 0.1,
                "2026-12-02T00:00:00+00:00", "v1", "YES",
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Directory resolution
# ---------------------------------------------------------------------------


def test_resolve_dashboard_dir_precedence(monkeypatch) -> None:
    assert resolve_dashboard_dir("/tmp/explicit") == Path("/tmp/explicit")
    monkeypatch.setenv("FINANCEBOT_DASHBOARD_DIR", "/tmp/from-env")
    assert resolve_dashboard_dir() == Path("/tmp/from-env")
    assert resolve_dashboard_dir(None) == Path("/tmp/from-env")
    monkeypatch.delenv("FINANCEBOT_DASHBOARD_DIR", raising=False)
    expected = (
        Path("/opt/financebot")
        if Path("/opt/financebot/models/graduation_inputs.json").is_file()
        else Path(".")
    )
    assert resolve_dashboard_dir() == expected


# ---------------------------------------------------------------------------
# 2. Empty directory: zero files created, all missing, all disarmed
# ---------------------------------------------------------------------------


def test_snapshot_empty_dir_creates_zero_files(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _file_inventory(empty) == []
    snapshot = load_v16_dashboard_snapshot(empty)
    assert _file_inventory(empty) == []
    assert len(snapshot.ledgers) > 0
    assert all(ledger.status == "missing" for ledger in snapshot.ledgers)
    assert snapshot.c_intel_usd == pytest.approx(0.0)
    assert snapshot.scorecard_sha256 != ""
    assert snapshot.graduation_status == "missing"
    assert all(v == "CONTINUE_PAPER" for v in snapshot.verdicts.values())
    assert set(snapshot.verdicts) == {"1A", "1B", "2A", "2B", "3"}
    assert snapshot.receipt_sha256 != ""
    assert len(snapshot.engine_progress) == 5
    assert all(item.overall_progress == 0.0 for item in snapshot.engine_progress)
    assert len(snapshot.live_arms) == 5
    assert all(not arm.armed for arm in snapshot.live_arms)
    assert snapshot.hl_status == "missing"
    assert snapshot.pm_positions_status == "missing"
    assert snapshot.scoring_status == "missing"
    assert snapshot.venues_runner_status == "missing"
    assert snapshot.risk_state_status == "missing"
    assert snapshot.portfolio_status == "missing"
    assert snapshot.equity_curve_status == "missing"
    assert snapshot.replays_status == "missing"
    assert snapshot.systemd_statuses == {}
    assert snapshot.check_systemd is False


# ---------------------------------------------------------------------------
# 3. Populated snapshot: exact loading + zero DB mutation
# ---------------------------------------------------------------------------


def test_snapshot_populated_sqlite_and_json_readonly(tmp_path: Path) -> None:
    models = _models_dir(tmp_path)
    _create_hl_db(models / "hl_paper.db")
    _create_pm_db(models / "polymarket_positions.db")
    _create_scoring_db(models / "scoring.db")

    graduation_inputs = {
        "engines": {
            "1A": {
                "verified_opportunities": 5, "days_observed": 3,
                "unrecovered_leg_failures": 0, "fill_integrity": 0.95,
                "net_pnl_usd": 10.0,
            },
            "1B": {
                "resolved_contracts": 50, "bss": 0.10, "net_pnl_usd": 25.0,
            },
            "2A": {
                "days_observed": 25, "hourly_ticks": 600,
                "net_annualized_yield": 0.15, "liquidations": 0,
                "max_drawdown": 0.05,
            },
        }
    }
    (models / "graduation_inputs.json").write_text(
        json.dumps(graduation_inputs), encoding="utf-8"
    )
    runner_state = {
        "cycles": 7,
        "first_cycle_at": "2026-12-01T00:00:00+00:00",
        "last_cycle_at": "2026-12-02T00:00:00+00:00",
        "venue_errors": {"hyperliquid": 1, "polymarket": 2, "kalshi": 3},
        "hl": {
            "cycles": 7, "errors": 1, "funding_points": 320,
            "open_carry_by_coin": {"BTC": {"notional_usd": 200.0}},
        },
        "pm": {
            "cycles": 7, "errors": 2, "maker_fills_checked": 10,
            "maker_fills_trade_through": 9,
            "arb": {"verified_total": 2, "negrisk": 1, "cross_venue": 1},
            "pending_maker_orders": {"m1": {"order_price": 0.35}},
        },
        "kalshi": {"cycles": 7, "errors": 3},
    }
    (models / "venues_runner_state.json").write_text(
        json.dumps(runner_state), encoding="utf-8"
    )
    (models / "risk_state.json").write_text(
        json.dumps(
            {
                "state": "FREEZE_NEW_ENTRIES",
                "high_watermark_equity": 12345.0,
                "equity_anchor": {
                    "ts": "2026-12-01T00:00:00+00:00",
                    "equity": 12000.0,
                    "window_complete": True,
                },
                "breaker": None,
                "schema_version": 2,
            }
        ),
        encoding="utf-8",
    )
    (models / "portfolio_state.json").write_text(
        json.dumps(
            {
                "fifo": {"AAPL": [[2.0, 100.0], [1.0, 120.0]], "MSFT": [[0.5, 200.0]]},
                "cash": 500.0,
                "equity": 800.0,
            }
        ),
        encoding="utf-8",
    )
    (models / "equity_curve.jsonl").write_text(
        "\n".join(
            json.dumps({"ts": f"2026-12-0{i}T00:00:00+00:00", "equity": 1000.0 + i})
            for i in (1, 2, 3)
        )
        + "\n",
        encoding="utf-8",
    )
    (models / "polymarket_blind_log.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "entry_type": "blind_estimate",
                    "estimate": {"estimate_id": f"est{i}", "odds_seen": False},
                }
            )
            for i in (1, 2, 3)
        )
        + "\n",
        encoding="utf-8",
    )

    before = {p: _digest(models / p) for p in ("hl_paper.db", "polymarket_positions.db", "scoring.db")}
    inventory_before = _file_inventory(tmp_path)

    snapshot = load_v16_dashboard_snapshot(tmp_path)

    after = {p: _digest(models / p) for p in ("hl_paper.db", "polymarket_positions.db", "scoring.db")}
    assert before == after
    assert _file_inventory(tmp_path) == inventory_before

    assert snapshot.graduation_status == "ok"
    # 1B has full marks -> live verdict; others stay in paper.
    assert snapshot.verdicts["1B"] == "GRADUATE_LIVE"
    assert snapshot.verdicts["1A"] == "CONTINUE_PAPER"
    assert snapshot.receipt_sha256 != ""

    assert snapshot.hl_status == "ok"
    assert len(snapshot.hl_sleeve_state) == 2
    sleeves = {r["sleeve"]: r for r in snapshot.hl_sleeve_state}
    assert sleeves["2A"]["realized_pnl_usd"] == pytest.approx(7.5)
    assert len(snapshot.hl_positions) == 2
    assert len(snapshot.hl_equity_curve) == 2
    assert len(snapshot.hl_sleeve_telemetry) == 1

    assert snapshot.pm_positions_status == "ok"
    assert len(snapshot.pm_positions) == 1
    assert snapshot.pm_positions[0]["market_id"] == "m1"
    assert snapshot.polymarket_positions == snapshot.pm_positions

    assert snapshot.scoring_status == "ok"
    assert len(snapshot.scoring_scores) == 1
    assert snapshot.scoring_summary["scores_count"] == 1
    assert snapshot.scoring_summary["scores_sum_pnl"] == pytest.approx(29.0)
    assert snapshot.scoring_summary["scores_avg_brier_skill"] == pytest.approx(0.2)

    assert len(snapshot.blind_log_tail) == 3
    assert all(e["estimate"]["odds_seen"] is False for e in snapshot.blind_log_tail)

    assert snapshot.runner_cycles == 7
    assert snapshot.hourly_ticks == 320
    assert snapshot.fill_integrity == pytest.approx(0.9)
    assert snapshot.arb_telemetry["verified_total"] == 2
    assert snapshot.pending_maker_orders["m1"]["order_price"] == pytest.approx(0.35)
    assert snapshot.open_carry_by_coin["BTC"]["notional_usd"] == pytest.approx(200.0)
    assert dict(snapshot.venue_errors)["kalshi"] == 3

    assert snapshot.risk_state_name == "FREEZE_NEW_ENTRIES"
    assert snapshot.high_watermark_equity == pytest.approx(12345.0)
    assert snapshot.equity_anchor["equity"] == pytest.approx(12000.0)
    assert snapshot.breaker is None

    assert snapshot.portfolio_cash == pytest.approx(500.0)
    assert snapshot.portfolio_equity == pytest.approx(800.0)
    by_symbol = {p["symbol"]: p for p in snapshot.portfolio_positions}
    assert by_symbol["AAPL"]["quantity"] == pytest.approx(3.0)
    assert by_symbol["AAPL"]["avg_price"] == pytest.approx((200.0 + 120.0) / 3.0)

    assert len(snapshot.equity_curve) == 3
    assert snapshot.equity_curve[-1]["equity"] == pytest.approx(1003.0)


def test_snapshot_blind_log_tail_is_last_50(tmp_path: Path) -> None:
    models = _models_dir(tmp_path)
    lines = [
        json.dumps({"entry_type": "blind_estimate", "n": i, "estimate": {"odds_seen": False}})
        for i in range(120)
    ]
    (models / "polymarket_blind_log.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    snapshot = load_v16_dashboard_snapshot(tmp_path)
    assert len(snapshot.blind_log_tail) == 50
    assert snapshot.blind_log_tail[0]["n"] == 70
    assert snapshot.blind_log_tail[-1]["n"] == 119


# ---------------------------------------------------------------------------
# 4. Corrupt handling: never crashes
# ---------------------------------------------------------------------------


def test_snapshot_corrupt_sqlite_never_crashes(tmp_path: Path) -> None:
    models = _models_dir(tmp_path)
    for name in ("hl_paper.db", "polymarket_positions.db", "scoring.db"):
        (models / name).write_bytes(b"this is not a sqlite database at all")
    snapshot = load_v16_dashboard_snapshot(tmp_path)
    assert snapshot.hl_status == "corrupt"
    assert snapshot.hl_sleeve_state == ()
    assert snapshot.hl_positions == ()
    assert snapshot.pm_positions_status == "corrupt"
    assert snapshot.pm_positions == ()
    assert snapshot.scoring_status == "corrupt"
    assert snapshot.scoring_scores == ()
    # Tournament ledger view agrees (also corrupt, never crashed).
    by_key = {ledger.key: ledger for ledger in snapshot.ledgers}
    assert by_key["hl_paper"].status == "corrupt"
    assert by_key["scoring"].status == "corrupt"


def test_snapshot_corrupt_graduation_inputs_is_explicit(tmp_path: Path) -> None:
    models = _models_dir(tmp_path)
    (models / "graduation_inputs.json").write_text("{not valid json", encoding="utf-8")
    snapshot = load_v16_dashboard_snapshot(tmp_path)
    assert snapshot.graduation_status == "corrupt"
    assert snapshot.graduation_error != ""
    assert all(v == "CONTINUE_PAPER" for v in snapshot.verdicts.values())
    assert snapshot.receipt_sha256 != ""


def test_snapshot_corrupt_runner_state_is_explicit(tmp_path: Path) -> None:
    models = _models_dir(tmp_path)
    (models / "venues_runner_state.json").write_text("[1,2", encoding="utf-8")
    (models / "risk_state.json").write_text("oops", encoding="utf-8")
    snapshot = load_v16_dashboard_snapshot(tmp_path)
    assert snapshot.venues_runner_status == "corrupt"
    assert snapshot.venues_runner_state == {}
    assert snapshot.risk_state_status == "corrupt"
    assert snapshot.runner_cycles == 0
    assert snapshot.risk_state_name is None


# ---------------------------------------------------------------------------
# 5. Engine progress math
# ---------------------------------------------------------------------------


def test_engine_progress_thresholds_and_clamping() -> None:
    from ops.graduation_gate import evaluate_graduation_gate

    engines = {
        "1B": {"resolved_contracts": 20, "bss": 0.01, "net_pnl_usd": 5.0},
        "1A": {
            "verified_opportunities": 10, "days_observed": 7,
            "unrecovered_leg_failures": 0, "fill_integrity": 0.45,
            "net_pnl_usd": 5.0,
        },
    }
    report = evaluate_graduation_gate(engines)
    items = {item.engine_id: item for item in compute_engine_progress(engines, report)}
    b_metrics = {m.metric: m for m in items["1B"].metrics}
    assert b_metrics["resolved_contracts"].progress == pytest.approx(0.5)
    assert b_metrics["resolved_contracts"].met is False
    assert b_metrics["bss"].progress == pytest.approx(0.5)
    assert b_metrics["bss"].met is False
    assert b_metrics["net_pnl_usd"].met is True
    a_metrics = {m.metric: m for m in items["1A"].metrics}
    assert a_metrics["verified_opportunities"].threshold == pytest.approx(20.0)
    assert a_metrics["fill_integrity"].progress == pytest.approx(0.5)
    assert a_metrics["unrecovered_leg_failures"].met is True
    assert a_metrics["unrecovered_leg_failures"].progress == pytest.approx(1.0)
    for item in items.values():
        assert 0.0 <= item.overall_progress <= 1.0
        for metric in item.metrics:
            assert 0.0 <= metric.progress <= 1.0
    # Missing engines still get full progress items with zero overall.
    assert items["2A"].overall_progress == 0.0
    assert items["3"].verdict == "CONTINUE_PAPER"


def test_engine_progress_min_opps_floor_never_lowers() -> None:
    from ops.graduation_gate import evaluate_graduation_gate

    engines = {
        "1A": {
            "verified_opportunities": 15, "days_observed": 14,
            "unrecovered_leg_failures": 0, "fill_integrity": 0.95,
            "net_pnl_usd": 10.0, "min_opps": 5,
        }
    }
    report = evaluate_graduation_gate(engines)
    items = {item.engine_id: item for item in compute_engine_progress(engines, report)}
    opps = {m.metric: m for m in items["1A"].metrics}["verified_opportunities"]
    # Submitted min_opps of 5 must not lower the hard 20 floor.
    assert opps.threshold == pytest.approx(20.0)
    assert opps.progress == pytest.approx(0.75)


# ---------------------------------------------------------------------------
# 6. Replays: explicit dir, default research dir, glob, synthetic honesty
# ---------------------------------------------------------------------------


def _combined_replay(provenance: str = "real_market_history", verified: object = True) -> dict:
    return {
        "data_provenance": provenance,
        "real_market_verified": verified,
        "hl_tsmom": {
            "data_provenance": provenance,
            "real_market_verified": verified,
            "trade_count": 30,
            "net_expectancy_usd": 5.0,
            "replay_ci_low": 0.5,
            "replay_ci_high": 10.0,
            "replay_completed": True,
            "max_drawdown": 0.05,
            "sharpe_annualized": 1.2,
        },
        "alpaca_catalyst": {
            "data_provenance": provenance,
            "real_market_verified": verified,
            "replay_events": 150,
            "trading_net_pnl_usd": 100.0,
            "sgov_carry_usd": 10.0,
            "replay_ci_low": 1.0,
            "replay_ci_high": 20.0,
            "mean_slippage_bps": 10.0,
            "max_drawdown": 0.07,
            "sharpe_annualized": 0.9,
        },
    }


def test_snapshot_replays_explicit_dir_and_provenance(tmp_path: Path) -> None:
    replays_dir = tmp_path / "my-replays"
    replays_dir.mkdir()
    (replays_dir / "W7-replays.json").write_text(
        json.dumps(_combined_replay()), encoding="utf-8"
    )
    snapshot = load_v16_dashboard_snapshot(tmp_path, replays_dir=replays_dir)
    assert snapshot.replays_status == "ok"
    assert snapshot.replays["2B"]["data_provenance"] == "real_market_history"
    assert snapshot.replays["2B"]["real_market_verified"] is True
    assert snapshot.replays["2B"]["trade_count"] == 30
    assert snapshot.replays["3"]["data_provenance"] == "real_market_history"
    assert snapshot.replays["3"]["real_market_verified"] is True
    assert snapshot.replays["3"]["replay_events"] == 150
    assert snapshot.replays["3"]["sgov_carry_usd"] == pytest.approx(10.0)


def test_snapshot_replays_synthetic_stays_unverified(tmp_path: Path) -> None:
    replays_dir = tmp_path / "replays"
    replays_dir.mkdir()
    (replays_dir / "r.json").write_text(
        json.dumps(_combined_replay("synthetic_fixture", False)), encoding="utf-8"
    )
    snapshot = load_v16_dashboard_snapshot(tmp_path, replays_dir=replays_dir)
    assert snapshot.replays["2B"]["data_provenance"] == "synthetic_fixture"
    assert snapshot.replays["2B"]["real_market_verified"] is False
    assert snapshot.replays["3"]["real_market_verified"] is False


@pytest.mark.parametrize(
    ("provenance", "verified"),
    [
        ("real_market_history", "false"),
        ("real_market_history", 1),
        ("synthetic_fixture", True),
    ],
)
def test_snapshot_replays_verified_coercion_regression(
    tmp_path: Path, provenance: str, verified: object
) -> None:
    replays_dir = tmp_path / "replays"
    replays_dir.mkdir()
    (replays_dir / "r.json").write_text(
        json.dumps(_combined_replay(provenance, verified)), encoding="utf-8"
    )
    snapshot = load_v16_dashboard_snapshot(tmp_path, replays_dir=replays_dir)
    assert snapshot.replays["2B"]["data_provenance"] == provenance
    assert snapshot.replays["2B"]["real_market_verified"] is False
    assert snapshot.replays["3"]["real_market_verified"] is False


def test_snapshot_replays_verified_not_overwritten_by_synthetic(tmp_path: Path) -> None:
    replays_dir = tmp_path / "replays"
    replays_dir.mkdir()
    # Alphabetically earlier file has real verified Engine 3.
    alpaca_real = {
        "alpaca_catalyst": {
            "data_provenance": "real_market_history",
            "real_market_verified": True,
            "replay_events": 41,
            "trading_net_pnl_usd": -1334.72,
            "sgov_carry_usd": 5.06,
        }
    }
    # Alphabetically later file has real verified 2B + synthetic placeholder for 3.
    hl_with_synth_3 = {
        "hl_tsmom": {
            "data_provenance": "real_market_history",
            "real_market_verified": True,
            "trade_count": 29,
            "net_expectancy_usd": 96.39,
        },
        "alpaca_catalyst": {
            "data_provenance": "synthetic_fixture",
            "real_market_verified": False,
            "replay_events": 96,
            "trading_net_pnl_usd": -112.11,
        },
    }
    (replays_dir / "W7-replays-alpaca-3-pead-live.json").write_text(
        json.dumps(alpaca_real), encoding="utf-8"
    )
    (replays_dir / "W7-replays-hl-2b-live.json").write_text(
        json.dumps(hl_with_synth_3), encoding="utf-8"
    )
    snapshot = load_v16_dashboard_snapshot(tmp_path, replays_dir=replays_dir)
    assert snapshot.replays["2B"]["real_market_verified"] is True
    assert snapshot.replays["2B"]["trade_count"] == 29
    assert snapshot.replays["3"]["real_market_verified"] is True
    assert snapshot.replays["3"]["data_provenance"] == "real_market_history"
    assert snapshot.replays["3"]["replay_events"] == 41


def test_snapshot_replays_default_research_dir_and_glob(tmp_path: Path) -> None:
    research = tmp_path / "artifacts" / "research"
    research.mkdir(parents=True)
    (research / "W7-replays.json").write_text(
        json.dumps(_combined_replay()), encoding="utf-8"
    )
    snapshot = load_v16_dashboard_snapshot(tmp_path)
    assert snapshot.replays_status == "ok"
    assert snapshot.replays["2B"]["trade_count"] == 30

    glob_base = tmp_path / "glob-case"
    glob_base.mkdir()
    target = glob_base / "w7_2b_replay.json"
    target.write_text(json.dumps(_combined_replay()), encoding="utf-8")
    pattern = str(glob_base / "w7_*_replay.json")
    snapshot2 = load_v16_dashboard_snapshot(glob_base, replays_dir=pattern)
    assert snapshot2.replays["3"]["replay_events"] == 150


# ---------------------------------------------------------------------------
# 7. Systemd: opt-in only, never raises
# ---------------------------------------------------------------------------


def test_systemd_statuses_opt_in_and_fail_closed(monkeypatch) -> None:
    import src.dashboard_v16_data as data_module

    snapshot = load_v16_dashboard_snapshot(".", check_systemd=False)
    assert snapshot.systemd_statuses == {}

    def _not_found(*args, **kwargs):
        raise FileNotFoundError("no systemctl")

    monkeypatch.setattr(data_module.subprocess, "run", _not_found)
    assert get_systemd_statuses(("financebot",)) == {"financebot": "unknown"}

    def _too_slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0] if args else "systemctl", timeout=2.0)

    monkeypatch.setattr(data_module.subprocess, "run", _too_slow)
    assert get_systemd_statuses(("financebot",)) == {"financebot": "unknown"}

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(data_module.subprocess, "run", _boom)
    assert get_systemd_statuses(("financebot",)) == {"financebot": "unknown"}

    # Opt-in snapshot path uses the same helper and never raises.
    monkeypatch.setattr(data_module.subprocess, "run", _not_found)
    snapshot2 = load_v16_dashboard_snapshot(".", check_systemd=True)
    assert snapshot2.systemd_statuses.get("financebot") == "unknown"


# ---------------------------------------------------------------------------
# 8. Capital router simulator
# ---------------------------------------------------------------------------


def test_simulate_capital_allocation_tiers() -> None:
    small = simulate_capital_allocation(1000.0)
    assert small["tier"] == "tier_1"
    assert sum(small["weights"].values()) == pytest.approx(1.0)
    assert small["venue_totals"]["PM"] == pytest.approx(0.55)
    assert small["venue_totals"]["HL"] == pytest.approx(0.40)
    assert small["venue_totals"]["Alpaca"] == pytest.approx(0.0)
    assert small["sgov_idle_cash_enabled"] is False
    assert small["venue_caps"]["PM"] == pytest.approx(0.60)
    assert small["venue_caps"]["HL"] == pytest.approx(0.45)
    assert small["venue_caps"]["Alpaca"] == pytest.approx(0.50)

    mid = simulate_capital_allocation(3000.0, alpaca_graduated=True)
    assert mid["tier"] == "tier_2"
    assert mid["venue_totals"]["Alpaca"] == pytest.approx(0.20)

    big = simulate_capital_allocation(25000.0, alpaca_graduated=True)
    assert big["tier"] == "tier_4"
    assert big["sgov_idle_cash_enabled"] is True
    # All venue caps hold at $25k.
    assert big["venue_totals"]["PM"] <= 0.60 + 1e-9
    assert big["venue_totals"]["HL"] <= 0.45 + 1e-9
    assert big["venue_totals"]["Alpaca"] <= 0.50 + 1e-9


def test_simulate_capital_allocation_demotion_and_caps() -> None:
    demoted = simulate_capital_allocation(3000.0, drawdowns={"polymarket": -0.31})
    assert "polymarket" in demoted["demoted_sleeves"]
    assert demoted["weights"]["polymarket"] == pytest.approx(0.0)

    pushed = simulate_capital_allocation(
        3000.0, g_hat_28d={"polymarket": 10.0, "kalshi": 10.0}
    )
    assert pushed["venue_totals"]["PM"] <= 0.60 + 1e-9

    throttled = simulate_capital_allocation(3000.0, regime_throttle=0.70)
    assert throttled["regime_throttle"] == pytest.approx(0.70)
    # Throttle pushes residual to reserve, caps still hold.
    assert throttled["venue_totals"]["PM"] <= 0.60 + 1e-9

    with pytest.raises(ValueError):
        simulate_capital_allocation(999.0)


# ---------------------------------------------------------------------------
# 9. Dashboard import + lazy UI imports
# ---------------------------------------------------------------------------


def test_dashboard_v16_imports_without_streamlit_side_effects() -> None:
    module = importlib.import_module("dashboard_v16")
    assert callable(getattr(module, "render"))
    # Top-level code must not pull streamlit/plotly (lazy inside render).
    tree = ast.parse(UI_PATH.read_text(encoding="utf-8"))
    top_level_modules: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_modules.add(node.module.split(".")[0])
    assert "streamlit" not in top_level_modules
    assert "plotly" not in top_level_modules
    # Lazy imports live inside render().
    render_fn = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "render"
    )
    lazy_modules: set[str] = set()
    for node in ast.walk(render_fn):
        if isinstance(node, ast.Import):
            for alias in node.names:
                lazy_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            lazy_modules.add(node.module.split(".")[0])
    assert "streamlit" in lazy_modules
    assert "plotly" in lazy_modules


# ---------------------------------------------------------------------------
# 10. AST guards: no forbidden imports, no writes, strict read-only SQLite
# ---------------------------------------------------------------------------


def _imported_modules(path: Path) -> tuple[set[str], set[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".")[0])
                if alias.asname:
                    names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
            for alias in node.names:
                names.add(alias.name)
                if alias.asname:
                    names.add(alias.asname)
    return modules, names


def test_ast_guard_no_forbidden_imports_or_writes() -> None:
    forbidden = {
        "alpaca", "urllib", "requests", "httpx", "eth_account", "web3",
        "py_clob_client", "TradingClient",
    }
    for path in (DATA_PATH, UI_PATH):
        assert path.is_file(), path
        modules, names = _imported_modules(path)
        assert modules.isdisjoint(forbidden), (path, modules & forbidden)
        assert "TradingClient" not in names, path
        text = path.read_text(encoding="utf-8")
        assert "/etc/financebot.env" not in text
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                attr = getattr(func, "attr", "")
                assert attr not in {
                    "write_text", "write_bytes", "mkdir", "makedirs",
                    "unlink", "rmdir", "rename", "replace",
                }, (path, attr)
        # sqlite connections must all be read-only.
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "connect"
            ):
                keywords = {kw.arg for kw in node.keywords}
                assert "uri" in keywords, "sqlite connect must pass uri=True"
                source_segment = ast.get_source_segment(text, node) or ""
                assert "mode=ro" in source_segment, source_segment


def test_sqlite_readonly_pattern_present() -> None:
    text = DATA_PATH.read_text(encoding="utf-8")
    assert "mode=ro" in text
    assert "uri=True" in text
    assert "is_file()" in text


# ---------------------------------------------------------------------------
# 11. Systemd unit directives + verify
# ---------------------------------------------------------------------------


def test_service_directives() -> None:
    assert SERVICE_PATH.is_file()
    text = SERVICE_PATH.read_text(encoding="utf-8")
    for required in (
        "Description=financeBot V16 read-only interactive dashboard (Streamlit)",
        "After=network-online.target",
        "Wants=network-online.target",
        "OnFailure=financebot-alert@%n.service",
        "StartLimitIntervalSec=1800",
        "StartLimitBurst=5",
        "Type=simple",
        "User=financebot",
        "Group=financebot",
        "WorkingDirectory=/opt/financebot",
        "Environment=PYTHONUNBUFFERED=1",
        "Environment=HOME=/tmp",
        "Environment=FINANCEBOT_DASHBOARD_DIR=/opt/financebot",
        "Environment=STREAMLIT_BROWSER_GATHER_USAGE_STATS=false",
        "--server.address 127.0.0.1",
        "--server.port 8501",
        "--server.headless true",
        "Restart=on-failure",
        "RestartSec=10",
        "MemoryMax=512M",
        "NoNewPrivileges=true",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "PrivateTmp=true",
        "StandardOutput=journal",
        "StandardError=journal",
        "SyslogIdentifier=financebot-dashboard",
        "WantedBy=multi-user.target",
    ):
        assert required in text, required


def test_service_verifies_clean() -> None:
    import shutil

    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze not available")
    result = subprocess.run(
        ["systemd-analyze", "verify", str(SERVICE_PATH)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, (
        f"rc={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
    )
