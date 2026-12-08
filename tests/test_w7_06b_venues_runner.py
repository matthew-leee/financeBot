"""SPEC-W7-06b offline tests: paper-only multi-venue runner loop.

100% offline: every cycle uses injected collectors/fetchers or the
deterministic ``--dry-run-fixtures`` smoke data; no test touches the network,
no ``*.db`` artifacts are left in the repository tree, and no synthetic
replay data is ever promoted to graduation proof.
"""

from __future__ import annotations

import ast
import configparser
import importlib.util
import json
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = PROJECT_ROOT / "ops" / "venues_paper_runner.py"
SERVICE_PATH = PROJECT_ROOT / "deploy" / "financebot-venues-runner.service"
NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runner = _load_module("venues_paper_runner_w706b", RUNNER_PATH)
tournament = _load_module("offensive_tournament_w706b", PROJECT_ROOT / "ops" / "offensive_tournament.py")
graduation_gate = _load_module("graduation_gate_w706b", PROJECT_ROOT / "ops" / "graduation_gate.py")


def _run_fixture_cycle(tmp_path: Path, **overrides):
    models = tmp_path / "models"
    kwargs = {"models_dir": models, "dry_run_fixtures": True, "now": NOW}
    kwargs.update(overrides)
    summary = runner.run_once(**kwargs)
    return models, summary


class _FailingHlCollector:
    def fetch_snapshots(self, symbols=("BTC",)):
        raise RuntimeError("hl network down")

    def fetch_funding_history(self, coin, start_ms, end_ms):
        raise RuntimeError("hl network down")


# ---------------------------------------------------------------------------
# 1. Full mocked cycle populates the real ledgers + tournament scorecard
# ---------------------------------------------------------------------------


def test_full_mocked_cycle_populates_ledgers_and_scorecard(tmp_path, capsys):
    models, summary = _run_fixture_cycle(tmp_path)
    for name in (
        "hl_paper.db",
        "polymarket_positions.db",
        "scoring.db",
        "polymarket_blind_log.jsonl",
        "venues_runner_state.json",
        "graduation_inputs.json",
    ):
        assert (models / name).is_file(), name
    assert summary["hl"]["status"] == "ok"
    assert summary["hl"]["carry_entries"] == 4
    assert summary["hl"]["tsmom_entries"] == 4
    assert summary["pm"]["status"] == "ok"
    assert summary["pm"]["positions_opened"] == 2
    assert summary["pm"]["scores_recorded"] == 1
    out = capsys.readouterr().out
    assert "[telemetry] venues_runner" in out

    # Blind-before-odds: persisted hash-chained estimates, odds never seen.
    blind_lines = (models / "polymarket_blind_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(blind_lines) == 2
    blind_entries = [json.loads(line) for line in blind_lines]
    for entry in blind_entries:
        assert entry["entry_type"] == "blind_estimate"
        assert entry["estimate"]["odds_seen"] is False
    assert blind_entries[1]["prev_hash"] == blind_entries[0]["entry_hash"]

    # Open PM position links back to its blind estimate (m2 stays open).
    conn = sqlite3.connect(str(models / "polymarket_positions.db"))
    rows = conn.execute(
        "SELECT position_id, market_id, blind_estimate_id FROM _positions"
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0][1] == "fixture-m2"
    assert rows[0][2] in {e["estimate"]["estimate_id"] for e in blind_entries}

    # Runner state records durable arb telemetry; maker orders are pending
    # (posted at best bid, never evaluated against their own snapshot).
    state = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state["cycles"] == 1
    assert state["pm"]["arb"]["verified_total"] == 2
    assert state["pm"]["maker_fills_checked"] == 0
    assert state["pm"]["maker_fills_trade_through"] == 0
    assert state["pm"]["pending_maker_orders"]["fixture-m1"]["order_price"] == pytest.approx(0.35)
    assert state["pm"]["pending_maker_orders"]["fixture-m2"]["order_price"] == pytest.approx(0.25)
    assert state["hl"]["funding_points"] == 320
    assert set(state["hl"]["open_carry_by_coin"]) == {"BTC", "ETH", "SOL", "HYPE"}

    scorecard = tournament.build_scorecard(models)
    by_key = {ledger.key: ledger for ledger in scorecard.ledgers}
    assert by_key["hl_paper"].status == "ok"
    assert by_key["hl_paper"].extra["observations"] > 0
    assert by_key["scoring"].status == "ok"
    assert by_key["scoring"].extra["scores_count"] == 1
    assert by_key["polymarket_positions"].status == "ok"
    assert by_key["polymarket_positions"].extra["observations"] > 0
    assert scorecard.engines["2A"]["status"] == "ok"
    assert scorecard.engines["2A"]["observations"] == 4
    assert scorecard.engines["2B"]["observations"] == 4
    assert scorecard.engines["1B"]["observations"] == 1
    assert scorecard.engines["1A"]["observations"] > 0


# ---------------------------------------------------------------------------
# 2. Graduation export parses cleanly and never graduates early
# ---------------------------------------------------------------------------


def test_graduation_inputs_continue_paper(tmp_path):
    models, _summary = _run_fixture_cycle(tmp_path)
    inputs_path = models / "graduation_inputs.json"
    engines = graduation_gate.load_inputs_document(inputs_path)
    assert set(engines) == {"1A", "1B", "2A", "2B", "3"}
    report = graduation_gate.evaluate_graduation_gate(engines)
    assert all(report.engines[e].verdict == "CONTINUE_PAPER" for e in engines)
    assert engines["2B"]["replay_completed"] is False
    assert engines["2B"]["replay_ci_low"] is None
    assert engines["3"]["replay_events"] == 0
    assert engines["1B"]["resolved_contracts"] == 1
    # Cycle 1 alone has no strictly-later maker evaluation: fail closed.
    assert engines["1A"]["fill_integrity"] is None
    assert graduation_gate.main(["--inputs", str(inputs_path)]) == 0


def test_missing_ledgers_export_fail_closed(tmp_path):
    models = tmp_path / "empty-models"
    document = runner.export_graduation_inputs(models_dir=models, now=NOW)
    assert (models / "graduation_inputs.json").is_file()
    report = graduation_gate.evaluate_graduation_gate(
        graduation_gate.load_inputs_document(models / "graduation_inputs.json")
    )
    assert all(report.engines[e].verdict == "CONTINUE_PAPER" for e in document["engines"])
    assert document["engines"]["2B"]["replay_completed"] is False
    assert document["engines"]["3"]["replay_events"] == 0


# ---------------------------------------------------------------------------
# 3. Synthetic replay rejection vs verified real replay propagation
# ---------------------------------------------------------------------------


def test_synthetic_replay_rejected_and_real_replay_propagates(tmp_path):
    models, _summary = _run_fixture_cycle(tmp_path)

    synthetic = tmp_path / "synthetic-replays.json"
    synthetic.write_text(
        json.dumps(
            {
                "data_provenance": "synthetic_fixture",
                "real_market_verified": False,
                "engines": {
                    "2B": {"replay_completed": True, "replay_ci_low": 0.5},
                    "3": {"replay_events": 500, "replay_ci_low": 0.5},
                },
            }
        ),
        encoding="utf-8",
    )
    document = runner.export_graduation_inputs(
        models_dir=models, replays_json=synthetic, now=NOW
    )
    assert document["engines"]["2B"]["replay_completed"] is False
    assert document["engines"]["2B"]["replay_ci_low"] is None
    assert document["engines"]["3"]["replay_events"] == 0
    assert document["engines"]["3"]["replay_ci_low"] is None
    assert any("rejected" in note for note in document["notes"])

    unverified = tmp_path / "unverified-replays.json"
    unverified.write_text(
        json.dumps(
            {
                "data_provenance": "real_market_history",
                "real_market_verified": False,
                "engines": {"3": {"replay_events": 500, "replay_ci_low": 0.5}},
            }
        ),
        encoding="utf-8",
    )
    document2 = runner.export_graduation_inputs(
        models_dir=models, replays_json=unverified, now=NOW
    )
    assert document2["engines"]["3"]["replay_events"] == 0
    assert document2["engines"]["3"]["replay_ci_low"] is None

    real = tmp_path / "real-replays.json"
    real.write_text(
        json.dumps(
            {
                "data_provenance": "real_market_history",
                "real_market_verified": True,
                "engines": {
                    "2B": {"replay_completed": True, "replay_ci_low": 0.01},
                    "3": {"replay_events": 120, "replay_ci_low": 0.02},
                },
            }
        ),
        encoding="utf-8",
    )
    document3 = runner.export_graduation_inputs(
        models_dir=models, replays_json=real, now=NOW
    )
    assert document3["engines"]["2B"]["replay_completed"] is True
    assert document3["engines"]["2B"]["replay_ci_low"] == pytest.approx(0.01)
    assert document3["engines"]["3"]["replay_events"] == 120
    assert document3["engines"]["3"]["replay_ci_low"] == pytest.approx(0.02)


# ---------------------------------------------------------------------------
# 4. Per-venue exception isolation (no crash, no fabricated prices)
# ---------------------------------------------------------------------------


def test_hl_failure_isolation_does_not_crash_pm(tmp_path, capsys):
    models, summary = _run_fixture_cycle(tmp_path, hl_collector=_FailingHlCollector())
    assert summary["hl"]["status"] == "error"
    assert "hl network down" in summary["hl"]["error"]
    out, err = capsys.readouterr()
    combined = out + err
    assert "[venues_runner] venue_error=hyperliquid" in combined
    assert "[telemetry] venues_runner" in combined
    # Polymarket cycle still ran end to end.
    assert summary["pm"]["status"] == "ok"
    assert summary["pm"]["positions_opened"] == 2
    assert (models / "scoring.db").is_file()
    assert (models / "polymarket_positions.db").is_file()
    # Zero fabricated HL ledger: the HL engine was never even constructed.
    assert not (models / "hl_paper.db").exists()
    state = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state["venue_errors"]["hyperliquid"] >= 1
    assert state["venue_errors"]["polymarket"] == 0
    # Graduation export still parses and stays on paper.
    report = graduation_gate.evaluate_graduation_gate(
        graduation_gate.load_inputs_document(models / "graduation_inputs.json")
    )
    assert all(report.engines[e].verdict == "CONTINUE_PAPER" for e in report.engines)


# ---------------------------------------------------------------------------
# 5. CLI: --once fixtures and --loop clean signal stop
# ---------------------------------------------------------------------------


def test_cli_once_dry_run_fixtures(tmp_path, capsys):
    models = tmp_path / "models"
    assert runner.main(
        ["--once", "--dry-run-fixtures", "--models-dir", str(models)]
    ) == 0
    out = capsys.readouterr().out
    assert "[telemetry] venues_runner" in out
    assert (models / "graduation_inputs.json").is_file()
    assert (models / "hl_paper.db").is_file()


def test_cli_loop_clean_signal_stop(tmp_path):
    models = tmp_path / "models"
    log_path = tmp_path / "loop.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(RUNNER_PATH),
                "--loop",
                "--interval-seconds",
                "0.2",
                "--dry-run-fixtures",
                "--models-dir",
                str(models),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
        )
        deadline = time.monotonic() + 20.0
        try:
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                if log_path.exists() and "[telemetry] venues_runner" in log_path.read_text(
                    encoding="utf-8", errors="replace"
                ):
                    break
                time.sleep(0.1)
            assert log_path.exists() and "[telemetry] venues_runner" in log_path.read_text(
                encoding="utf-8", errors="replace"
            )
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=15) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    assert (models / "graduation_inputs.json").is_file()


# ---------------------------------------------------------------------------
# 6. AST zero-signing / zero-real-money / zero-mainnet-write guard
# ---------------------------------------------------------------------------


def test_ast_zero_real_money_guard_on_runner():
    banned_roots = {
        "eth_account",
        "web3",
        "py_clob_client",
        "cryptography",
        "ecdsa",
        "nacl",
        "requests",
        "httpx",
        "ccxt",
    }
    banned_attrs = {
        "sign_transaction",
        "sign_message",
        "sign_order",
        "send_transaction",
        "post_order",
        "create_order",
        "place_order",
        "modify_order",
        "cancel_order",
        "submit_order",
    }
    banned_names = {"PRIVATE_KEY", "API_SECRET", "MNEMONIC", "SEED_PHRASE"}
    text = RUNNER_PATH.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(RUNNER_PATH))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned_roots, alias.name
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if node.level == 0:
                assert root not in banned_roots, root
        elif isinstance(node, ast.Attribute):
            assert node.attr not in banned_attrs, node.attr
            assert node.attr != "private_key"
        elif isinstance(node, ast.Name):
            assert node.id not in banned_names, node.id
            assert node.id.lower() != "private_key"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            lowered = node.value.lower()
            assert "private_key" not in lowered
            assert "hyperliquid.xyz/exchange" not in lowered
            assert "clob.polymarket.com/order" not in lowered
    # Wiring evidence: read-only collectors/engines actually referenced.
    for token in (
        "HyperliquidReadOnlyCollector",
        "HlOffensivePaperEngine",
        "PolymarketPaperEngine",
        "KalshiPaperCollector",
        "validate_polymarket_url",
        "validate_kalshi_url",
        "scan_negrisk_partition",
        "evaluate_cross_venue_parity",
        "scan_monotonicity_arb",
        "build_scorecard",
    ):
        assert token in text, token
    # No *.db artifacts were left in the repository tree by these tests.
    assert not list(PROJECT_ROOT.glob("*.db"))


# ---------------------------------------------------------------------------
# 7. Systemd unit directives
# ---------------------------------------------------------------------------


def _unit_keys(path: Path, section: str) -> dict[str, str]:
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    assert parser.has_section(section), f"{path.name} missing [{section}]"
    return dict(parser.items(section))


def test_runner_service_directives():
    assert SERVICE_PATH.is_file()
    unit_section = _unit_keys(SERVICE_PATH, "Unit")
    assert unit_section.get("Description") == (
        "financeBot 24/7 paper-only multi-venue collector & runner"
    )
    assert unit_section.get("After") == "network-online.target time-sync.target"
    assert unit_section.get("Wants") == "network-online.target time-sync.target"
    assert unit_section.get("OnFailure") == "financebot-alert@%n.service"
    assert unit_section.get("StartLimitIntervalSec") == "1800"
    assert unit_section.get("StartLimitBurst") == "5"
    service = _unit_keys(SERVICE_PATH, "Service")
    assert service.get("Type") == "simple"
    assert service.get("User") == "financebot"
    assert service.get("Group") == "financebot"
    assert service.get("WorkingDirectory") == "/opt/financebot"
    assert (service.get("EnvironmentFile") or "").startswith("/etc/financebot.env")
    text = SERVICE_PATH.read_text(encoding="utf-8")
    assert "Environment=PYTHONUNBUFFERED=1" in text
    assert "Environment=FINANCEBOT_PAPER=true" in text
    assert service.get("ExecStart") == (
        "/opt/financebot/.venv/bin/python "
        "/opt/financebot/ops/venues_paper_runner.py --loop"
    )
    assert service.get("Restart") == "on-failure"
    assert service.get("RestartSec") == "15"
    assert service.get("MemoryMax") == "1G"
    assert service.get("NoNewPrivileges") == "true"
    assert service.get("ProtectSystem") == "full"
    assert service.get("ProtectHome") == "read-only"
    assert service.get("PrivateTmp") == "true"
    assert service.get("StandardOutput") == "journal"
    assert service.get("StandardError") == "journal"
    assert service.get("SyslogIdentifier") == "financebot-venues-runner"
    install = _unit_keys(SERVICE_PATH, "Install")
    assert install.get("WantedBy") == "multi-user.target"


# ---------------------------------------------------------------------------
# 8. B1 regression: repeat HL cycles must add zero ticks / zero PnL
# ---------------------------------------------------------------------------


def _hl_position_stats(models: Path):
    conn = sqlite3.connect(str(models / "hl_paper.db"))
    count, total = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(net_pnl_usd),0.0) FROM hl_positions"
    ).fetchone()
    count_2b, total_2b = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(net_pnl_usd),0.0) FROM hl_positions WHERE sleeve='2B'"
    ).fetchone()
    conn.close()
    return count, float(total), count_2b, float(total_2b)


def test_hl_repeat_cycles_zero_inflation(tmp_path):
    models = tmp_path / "models"
    runner.run_once(models_dir=models, dry_run_fixtures=True, now=NOW)
    count1, pnl1, count_2b1, pnl_2b1 = _hl_position_stats(models)
    grad1 = json.loads((models / "graduation_inputs.json").read_text(encoding="utf-8"))[
        "engines"
    ]
    assert count1 == 8  # 4 OPEN 2A + 4 CLOSED 2B after cycle 1
    for _ in range(2):
        runner.run_once(
            models_dir=models, dry_run_fixtures=True, now=NOW
        )
        count, pnl, count_2b, pnl_2b = _hl_position_stats(models)
        grad = json.loads(
            (models / "graduation_inputs.json").read_text(encoding="utf-8")
        )["engines"]
        assert count == count1
        assert pnl == pytest.approx(pnl1)
        assert count_2b == count_2b1
        assert pnl_2b == pytest.approx(pnl_2b1)
        assert grad["2A"]["hourly_ticks"] == grad1["2A"]["hourly_ticks"] == 320
        assert grad["2A"]["net_annualized_yield"] == grad1["2A"]["net_annualized_yield"] == 0.0
    state = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state["hl"]["funding_points"] == 320
    assert state["hl"]["carry_entries"] == 4
    assert state["hl"]["tsmom_entries"] == 4
    report = graduation_gate.evaluate_graduation_gate(
        graduation_gate.load_inputs_document(models / "graduation_inputs.json")
    )
    assert report.engines["2A"].verdict == "CONTINUE_PAPER"


class _FlatHlCollector:
    """Same snapshots + same funding timestamps on every call (flat history)."""

    def __init__(self, base: datetime) -> None:
        self._base = base
        self._inner = runner._FixtureHlCollector(base)
        self._end_ms = int(base.timestamp() * 1000)

    def fetch_snapshots(self, symbols=("BTC", "ETH", "SOL", "HYPE")):
        snaps = self._inner.fetch_snapshots(symbols=tuple(symbols))
        # Normalize timestamps to base so repeats are byte-identical history.
        normalized = []
        for snap in snaps:
            normalized.append(snap)
        return tuple(normalized)

    def fetch_funding_history(self, coin, start_ms, end_ms):
        _ = (start_ms, end_ms)
        return tuple(
            runner.FundingHistoryPoint(
                coin=coin,
                time_ms=self._end_ms - (79 - index) * 3_600_000,
                funding_rate=0.25 / 8760.0,
            )
            for index in range(80)
        )


def test_hl_flat_22day_no_false_graduation(tmp_path):
    models = tmp_path / "models"
    flat = _FlatHlCollector(NOW)
    for index in range(12):
        runner.run_once(
            models_dir=models,
            now=NOW + timedelta(days=2 * index),
            hl_collector=flat,
            dry_run_fixtures=True,
        )
    grad = json.loads((models / "graduation_inputs.json").read_text(encoding="utf-8"))[
        "engines"
    ]
    assert grad["2A"]["days_observed"] >= 21
    assert grad["2A"]["hourly_ticks"] == 320  # distinct hours only, flat history
    assert grad["2A"]["hourly_ticks"] < 500
    assert grad["2A"]["net_annualized_yield"] < 0.12
    state = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state["hl"]["funding_points"] == 320
    report = graduation_gate.evaluate_graduation_gate(
        graduation_gate.load_inputs_document(models / "graduation_inputs.json")
    )
    assert report.engines["2A"].verdict == "CONTINUE_PAPER"
    count, _pnl, count_2b, _pnl_2b = _hl_position_stats(models)
    assert count == 8
    assert count_2b == 4


# ---------------------------------------------------------------------------
# 9. B2 regression: repeat PM cycles must not duplicate blinds or positions
# ---------------------------------------------------------------------------


def test_pm_repeat_cycles_no_duplicate_blind_or_positions(tmp_path):
    models = tmp_path / "models"
    runner.run_once(models_dir=models, dry_run_fixtures=True, now=NOW)
    blind1 = len(
        (models / "polymarket_blind_log.jsonl").read_text(encoding="utf-8").splitlines()
    )
    conn = sqlite3.connect(str(models / "polymarket_positions.db"))
    pos1 = conn.execute("SELECT COUNT(*) FROM _positions").fetchone()[0]
    conn.close()
    assert (blind1, pos1) == (2, 1)
    for _ in range(2):
        summary = runner.run_once(
            models_dir=models, dry_run_fixtures=True, now=NOW
        )
        assert summary["pm"]["blind_estimates"] == 0
        assert summary["pm"]["positions_opened"] == 0
        blind = len(
            (models / "polymarket_blind_log.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        conn = sqlite3.connect(str(models / "polymarket_positions.db"))
        pos = conn.execute("SELECT COUNT(*) FROM _positions").fetchone()[0]
        conn.close()
        assert blind == blind1
        assert pos == pos1


# ---------------------------------------------------------------------------
# 10. B3 regression: maker fill integrity needs a strictly later snapshot
# ---------------------------------------------------------------------------


def _maker_market(market_id: str):
    return runner.MarketMeta(
        market_id=market_id,
        question="Maker market?",
        resolution_rules="YES if the maker test resolves yes.",
        close_time=datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
        cluster_id="maker-cluster",
        yes_token_id=f"yes-{market_id}",
        no_token_id=f"no-{market_id}",
        category="economics",
    )


def _maker_blind(market_id: str):
    return {
        market_id: {
            "probability": 0.90,
            "lower_bound": 0.80,
            "rationale": "maker blind",
            "evidence_event_ids": [f"e-{market_id}"],
            "model_or_rule": "maker-model",
        }
    }


def _book(market_id: str, received_at: datetime, best_bid: float, best_ask: float):
    return runner.BookSnapshot(
        venue="polymarket",
        market_id=market_id,
        exchange_ts=received_at,
        received_at=received_at,
        bids=((best_bid, 1000.0),),
        asks=((best_ask, 1000.0),),
        checksum=f"maker:{market_id}:{received_at.isoformat()}",
        raw_hash=f"maker:{market_id}:{received_at.isoformat()}",
    )


def test_maker_fill_integrity_pending_and_strictly_later(tmp_path):
    later = NOW + timedelta(hours=1)
    for label, second_ask, expected in (
        ("nonfill", 0.45, 0.0),
        ("fill", 0.35, 1.0),
    ):
        models = tmp_path / label / "models"
        market_id = f"maker-{label}"
        market = _maker_market(market_id)
        blind = _maker_blind(market_id)

        def fetcher1(market_arg, _bid=0.40, _ask=0.50, _at=NOW):
            return _book(market_arg.market_id, _at, _bid, _ask)

        runner.run_once(
            models_dir=models,
            dry_run_fixtures=True,
            now=NOW,
            pm_markets=(market,),
            pm_blind_estimates=blind,
            pm_fetcher=fetcher1,
        )
        state = json.loads(
            (models / "venues_runner_state.json").read_text(encoding="utf-8")
        )
        assert state["pm"]["maker_fills_checked"] == 0
        assert state["pm"]["pending_maker_orders"][market_id]["order_price"] == (
            pytest.approx(0.40)
        )
        # Cycle 1 alone never fabricates fill_integrity 1.0.
        grad1 = json.loads(
            (models / "graduation_inputs.json").read_text(encoding="utf-8")
        )["engines"]
        assert grad1["1A"]["fill_integrity"] is None

        def fetcher2(market_arg, _ask=second_ask, _at=later):
            return _book(market_arg.market_id, _at, round(_ask - 0.05, 2), _ask)

        runner.run_once(
            models_dir=models,
            dry_run_fixtures=True,
            now=later,
            pm_markets=(market,),
            pm_blind_estimates=blind,
            pm_fetcher=fetcher2,
        )
        state2 = json.loads(
            (models / "venues_runner_state.json").read_text(encoding="utf-8")
        )
        assert state2["pm"]["maker_fills_checked"] == 1
        grad2 = json.loads(
            (models / "graduation_inputs.json").read_text(encoding="utf-8")
        )["engines"]
        assert grad2["1A"]["fill_integrity"] == pytest.approx(expected)
        if label == "fill":
            assert grad2["1A"]["fill_integrity"] > 0


# ---------------------------------------------------------------------------
# 11. SPEC-W7-06d: Gamma discovery filters + strips odds before blind
# ---------------------------------------------------------------------------


def test_discover_polymarket_markets_filters_and_strips_odds_before_blind(tmp_path):
    valid_iso = (NOW + timedelta(days=10)).isoformat()
    far_iso = (NOW + timedelta(days=45)).isoformat()
    past_iso = (NOW - timedelta(days=1)).isoformat()
    gamma_payload = [
        {
            "id": "gamma-m1",
            "question": "Will alpha resolve yes?",
            "description": "YES if alpha resolves yes by deadline.",
            "endDate": valid_iso,
            "clobTokenIds": '["yes-g1", "no-g1"]',
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "outcomePrices": ["0.99"],
            "bestBid": 0.99,
            "bestAsk": 0.99,
            "lastTradePrice": 0.99,
            "spread": 0.02,
            "oneDayPriceChange": 0.11,
            "category": "economics",
        },
        {
            "id": "gamma-m2",
            "question": "Will beta resolve yes?",
            "resolutionSource": "YES if beta resolves yes by deadline.",
            "endDate": valid_iso,
            "clobTokenIds": ["yes-g2", "no-g2"],
            "active": True,
            "closed": False,
            "enable_order_book": True,
            "outcomePrices": ["0.98"],
            "bestBid": 0.98,
            "bestAsk": 0.98,
            "category": "economics",
        },
        {
            "id": "gamma-closed",
            "question": "Closed market?",
            "description": "YES if closed resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": ["yes-c", "no-c"],
            "active": True,
            "closed": True,
            "enableOrderBook": True,
            "category": "economics",
        },
        {
            "id": "gamma-far",
            "question": "Far market?",
            "description": "YES if far resolves yes.",
            "endDate": far_iso,
            "clobTokenIds": ["yes-f", "no-f"],
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "category": "economics",
        },
        {
            "id": "gamma-nobook",
            "question": "No book market?",
            "description": "YES if nobook resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": ["yes-n", "no-n"],
            "active": True,
            "closed": False,
            "enableOrderBook": False,
            "category": "economics",
        },
        {
            "id": "gamma-badtoken",
            "question": "Bad token market?",
            "description": "YES if badtoken resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": '["only-one"]',
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "category": "economics",
        },
        {
            "id": "gamma-past",
            "question": "Past market?",
            "description": "YES if past resolves yes.",
            "endDate": past_iso,
            "clobTokenIds": ["yes-p", "no-p"],
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "category": "economics",
        },
        {
            "id": "gamma-archived",
            "question": "Archived market?",
            "description": "YES if archived resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": ["yes-a", "no-a"],
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "archived": True,
            "category": "economics",
        },
    ]
    seen_urls: list[str] = []

    def gamma_transport(url, timeout):
        assert url.startswith("https://gamma-api.polymarket.com/markets?")
        assert "active=true" in url and "closed=false" in url and "limit=" in url
        assert runner.validate_polymarket_url(url) == url
        seen_urls.append(url)
        return {"data": gamma_payload}

    captured: list[object] = []

    def blind_estimator(meta):
        captured.append(meta)
        assert not hasattr(meta, "outcomePrices")
        assert not hasattr(meta, "bestBid")
        assert not hasattr(meta, "bestAsk")
        allowed_attrs = {
            "market_id",
            "question",
            "resolution_rules",
            "close_time",
            "cluster_id",
            "yes_token_id",
            "no_token_id",
            "category",
            "ambiguous_rules",
        }
        assert set(vars(meta).keys()) <= allowed_attrs
        assert "0.99" not in str(vars(meta))
        assert "0.98" not in str(vars(meta))
        return (0.90, 0.10, "test-blind-model")

    markets, blinds, partitions = runner.discover_polymarket_markets(
        transport=gamma_transport,
        now=NOW,
        limit=20,
        blind_estimator=blind_estimator,
    )
    assert len(seen_urls) == 1
    market_ids = {market.market_id for market in markets}
    assert market_ids == {"gamma-m1", "gamma-m2"}
    by_id = {market.market_id: market for market in markets}
    assert by_id["gamma-m1"].yes_token_id == "yes-g1"
    assert by_id["gamma-m1"].no_token_id == "no-g1"
    assert by_id["gamma-m2"].yes_token_id == "yes-g2"
    assert len(captured) == 2
    assert {meta.market_id for meta in captured} == {"gamma-m1", "gamma-m2"}
    assert set(blinds) == {"gamma-m1", "gamma-m2"}
    for entry in blinds.values():
        assert entry["probability"] == pytest.approx(0.90)
        assert entry["lower_bound"] == pytest.approx(0.80)
        assert entry["model_or_rule"] == "test-blind-model"
    assert partitions == ()

    # BlindEstimate is persisted strictly before any CLOB /book fetch.
    models = tmp_path / "models-then-book"
    book_seen: list[str] = []

    def pm_fetcher(market):
        blind_path = models / "polymarket_blind_log.jsonl"
        assert blind_path.is_file()
        lines = blind_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) >= 1
        book_seen.append(market.market_id)
        return runner.BookSnapshot(
            venue="polymarket",
            market_id=market.market_id,
            exchange_ts=NOW,
            received_at=NOW,
            bids=((0.35, 1000.0),),
            asks=((0.40, 1000.0),),
            checksum=f"gamma:{market.market_id}",
            raw_hash=f"gamma:{market.market_id}",
        )

    runner.run_pm_cycle(
        models_dir=models,
        now=NOW,
        pm_markets=markets,
        pm_blind_estimates=blinds,
        pm_fetcher=pm_fetcher,
    )
    assert set(book_seen) == {"gamma-m1", "gamma-m2"}
    blind_entries = [
        json.loads(line)
        for line in (models / "polymarket_blind_log.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
    ]
    assert len(blind_entries) == 2
    for entry in blind_entries:
        assert entry["estimate"]["odds_seen"] is False


# ---------------------------------------------------------------------------
# 11b. SPEC-W7-06f: Gamma page is volume-ranked, wider and still blind
# ---------------------------------------------------------------------------


def test_discover_polymarket_gamma_url_is_volume_ranked_and_wider():
    valid_iso = (NOW + timedelta(days=10)).isoformat()

    def raw(market_id, volume):
        return {
            "id": market_id,
            "question": f"Will {market_id} resolve yes?",
            "description": "YES if this market resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": [f"yes-{market_id}", f"no-{market_id}"],
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "category": "economics",
            "volume24hr": volume,
            "outcomePrices": ["0.77"],
            "bestBid": 0.76,
            "bestAsk": 0.78,
        }

    # Deliberately unsorted: local ordering must still rank by 24h volume.
    payload = [
        raw("gamma-low", 250.0),
        raw("gamma-high", 50_000.0),
        raw("gamma-zero", 0.0),
    ]
    seen_urls: list[str] = []
    captured: list[object] = []

    def gamma_transport(url, timeout):
        assert runner.validate_polymarket_url(url) == url
        seen_urls.append(url)
        return {"data": payload}

    def blind_estimator(meta):
        captured.append(meta)
        assert "volume24hr" not in vars(meta)
        assert "outcomePrices" not in vars(meta)
        assert "bestBid" not in vars(meta)
        assert "bestAsk" not in vars(meta)
        return (0.55, 0.05, "volume-ranked-blind-model")

    markets, blinds, _partitions = runner.discover_polymarket_markets(
        transport=gamma_transport,
        now=NOW,
        limit=20,
        blind_estimator=blind_estimator,
    )
    assert [market.market_id for market in markets] == [
        "gamma-high",
        "gamma-low",
        "gamma-zero",
    ]
    assert set(blinds) == {"gamma-high", "gamma-low", "gamma-zero"}
    assert len(captured) == 3
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0]).query)
    assert query["order"] == ["volume24hr"]
    assert query["ascending"] == ["false"]
    assert int(query["limit"][0]) >= 100
    assert int(query["limit"][0]) == 100

    # Wider selection caps the page at 500 even when 5x exceeds it.
    runner.discover_polymarket_markets(
        transport=gamma_transport,
        now=NOW,
        limit=100,
        blind_estimator=blind_estimator,
    )
    capped_query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[1]).query)
    assert int(capped_query["limit"][0]) == 500


# ---------------------------------------------------------------------------
# 12. SPEC-W7-06d: NegRisk requires non-augmented exhaustiveness
# ---------------------------------------------------------------------------


def test_discover_polymarket_negrisk_requires_non_augmented_exhaustiveness():
    valid_iso = (NOW + timedelta(days=10)).isoformat()

    def raw(market_id, **extra):
        base = {
            "id": market_id,
            "question": f"Will {market_id} resolve yes?",
            "description": "YES if this outcome resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": [f"yes-{market_id}", f"no-{market_id}"],
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "category": "economics",
        }
        base.update(extra)
        return base

    payload = [
        raw("neg-a", negRiskMarketID="neg-group-1", negRisk=True, negRiskAugmented=False),
        raw("neg-b", negRiskMarketID="neg-group-1", negRisk=True, negRiskAugmented=False),
        raw("evt-a", event_id="event-exhaustive", negRisk=True, negRiskAugmented=False),
        raw("evt-b", event_id="event-exhaustive", negRisk=True, negRiskAugmented=False),
        raw(
            "title-a",
            groupItemTitle="title-group-1",
            negRisk=True,
            negRiskAugmented=False,
        ),
        raw(
            "title-b",
            groupItemTitle="title-group-1",
            negRisk=True,
            negRiskAugmented=False,
        ),
        raw("aug-a", negRiskMarketID="neg-group-aug", negRisk=True, negRiskAugmented=True),
        raw("aug-b", negRiskMarketID="neg-group-aug", negRisk=True, negRiskAugmented=True),
        raw("single-a", negRiskMarketID="neg-group-single", negRisk=True, negRiskAugmented=False),
        raw("plain-a", event_id="event-plain", negRisk=False, negRiskAugmented=False),
        raw("plain-b", event_id="event-plain", negRisk=False, negRiskAugmented=False),
        raw("missing-a", negRiskMarketID="neg-group-missing", negRisk=True),
        raw("missing-b", negRiskMarketID="neg-group-missing", negRisk=True),
    ]

    def gamma_transport(url, timeout):
        assert runner.validate_polymarket_url(url) == url
        return payload

    markets, _blinds, partitions = runner.discover_polymarket_markets(
        transport=gamma_transport, now=NOW, limit=50
    )
    assert {m.market_id for m in markets} == {item["id"] for item in payload}
    assert len(partitions) == 3
    partition_sets = {frozenset(p["market_ids"]) for p in partitions}
    assert frozenset({"neg-a", "neg-b"}) in partition_sets
    assert frozenset({"evt-a", "evt-b"}) in partition_sets
    assert frozenset({"title-a", "title-b"}) in partition_sets
    grouped_ids = set()
    for partition in partitions:
        assert partition["is_exhaustive"] is True
        assert len(partition["legs"]) >= 2
        assert len(partition["market_ids"]) >= 2
        grouped_ids.update(partition["market_ids"])
    for forbidden in (
        "aug-a",
        "aug-b",
        "single-a",
        "plain-a",
        "plain-b",
        "missing-a",
        "missing-b",
    ):
        assert forbidden not in grouped_ids


# ---------------------------------------------------------------------------
# 13. SPEC-W7-06d: Kalshi discovery filters open within horizon + caps
# ---------------------------------------------------------------------------


def test_discover_kalshi_markets_filters_open_within_horizon():
    soon_iso = (NOW + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    mid_iso = (NOW + timedelta(days=5)).isoformat()
    far_iso = (NOW + timedelta(days=45)).isoformat()
    past_iso = (NOW - timedelta(days=1)).isoformat()
    payload = {
        "markets": [
            {
                "ticker": "KEL-1",
                "status": "open",
                "title": "Will alpha happen?",
                "close_time": soon_iso,
                "volume_24h": 9900,
            },
            {
                "ticker": "KEL-2",
                "status": "active",
                "title": "Will beta happen?",
                "expiration_time": mid_iso,
                "volume_24h": 9800,
            },
            {
                "ticker": "KEL-3",
                "status": "open",
                "rules_primary": "YES if gamma happens.",
                "close_time": mid_iso,
                "volume_24h": 9700,
            },
            {
                "ticker": "KEL-CLOSED",
                "status": "closed",
                "title": "Closed market?",
                "close_time": mid_iso,
            },
            {
                "ticker": "KEL-FAR",
                "status": "open",
                "title": "Far market?",
                "close_time": far_iso,
            },
            {
                "ticker": "KEL-PAST",
                "status": "open",
                "title": "Past market?",
                "close_time": past_iso,
            },
            {"ticker": "", "status": "open", "title": "No ticker?", "close_time": mid_iso},
            {"ticker": "KEL-NOTITLE", "status": "open", "title": "", "close_time": mid_iso},
            {"ticker": "KEL-NOCLOSE", "status": "open", "title": "No close?"},
        ]
    }
    # Add extra valid markets to exercise the cap.
    for index in range(4, 12):
        payload["markets"].append(
            {
                "ticker": f"KEL-{index}",
                "status": "open",
                "title": f"Extra {index}?",
                "close_time": mid_iso,
                "volume_24h": 10_000 - 100 * index,
            }
        )
    seen_urls: list[str] = []

    def kalshi_transport(url, timeout):
        assert url.startswith("https://api.elections.kalshi.com/trade-api/v2/markets?")
        assert runner.validate_kalshi_url(url) == url
        seen_urls.append(url)
        return payload

    tickers = runner.discover_kalshi_markets(
        transport=kalshi_transport, now=NOW, limit=20
    )
    assert len(seen_urls) == 1
    assert "KEL-1" in tickers and "KEL-2" in tickers and "KEL-3" in tickers
    for forbidden in ("KEL-CLOSED", "KEL-FAR", "KEL-PAST", "KEL-NOTITLE", "KEL-NOCLOSE"):
        assert forbidden not in tickers
    assert "" not in tickers
    assert len(tickers) == 11
    capped = runner.discover_kalshi_markets(
        transport=kalshi_transport, now=NOW, max_kalshi_markets=3
    )
    assert capped == ("KEL-1", "KEL-2", "KEL-3")


# ---------------------------------------------------------------------------
# 13b. SPEC-W7-06f: Kalshi dead markets filtered, liquid markets ranked
# ---------------------------------------------------------------------------


def test_discover_kalshi_markets_filters_dead_and_ranks_by_liquidity():
    close_iso = (NOW + timedelta(days=10)).isoformat()

    def market(ticker, **activity):
        payload = {
            "ticker": ticker,
            "status": "open",
            "title": f"Will {ticker} happen?",
            "close_time": close_iso,
        }
        payload.update(activity)
        return payload

    payload = {
        "markets": [
            market(
                "KEL-DEAD",
                volume_24h=0,
                volume=0,
                open_interest=0,
                liquidity=0,
            ),
            market("KEL-NOACTIVITY"),
            market(
                "KEL-GARBAGE",
                volume_24h="bad",
                open_interest_fp="nan",
                liquidity_dollars="-5.00",
            ),
            market("KEL-LOW", volume_24h=10, open_interest=1),
            market("KEL-MID", volume_24h=500, open_interest=50),
            market("KEL-HIGH", volume_24h=5000, open_interest=5),
            market("KEL-OI", volume_24h=100, open_interest=500),
            market("KEL-TIE-B", volume_24h=50),
            market("KEL-TIE-A", volume_24h=50),
        ]
    }
    seen_urls: list[str] = []

    def kalshi_transport(url, timeout):
        assert runner.validate_kalshi_url(url) == url
        seen_urls.append(url)
        return payload

    tickers = runner.discover_kalshi_markets(
        transport=kalshi_transport, now=NOW, limit=15
    )
    assert tickers == (
        "KEL-HIGH",
        "KEL-MID",
        "KEL-OI",
        "KEL-TIE-A",
        "KEL-TIE-B",
        "KEL-LOW",
    )
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0]).query)
    assert query["status"] == ["open"]
    assert query["mve_filter"] == ["exclude"]
    assert int(query["min_close_ts"][0]) == int(NOW.timestamp())
    assert int(query["max_close_ts"][0]) == int(
        (NOW + timedelta(days=runner.DISCOVERY_MAX_HORIZON_DAYS)).timestamp()
    )
    assert int(query["limit"][0]) >= 100
    assert int(query["limit"][0]) == 100

    # The dead/zero-activity markets never reach the runner in live mode.
    for dead in ("KEL-DEAD", "KEL-NOACTIVITY", "KEL-GARBAGE"):
        assert dead not in tickers

    # Explicit opt-out preserves the raw listing (including zero activity).
    unfiltered = runner.discover_kalshi_markets(
        transport=kalshi_transport,
        now=NOW,
        limit=15,
        require_liquidity=False,
    )
    assert set(unfiltered) == {
        "KEL-DEAD",
        "KEL-NOACTIVITY",
        "KEL-GARBAGE",
        "KEL-LOW",
        "KEL-MID",
        "KEL-HIGH",
        "KEL-OI",
        "KEL-TIE-A",
        "KEL-TIE-B",
    }
    assert unfiltered[:3] == ("KEL-HIGH", "KEL-MID", "KEL-OI")
    assert unfiltered[-3:] == ("KEL-DEAD", "KEL-GARBAGE", "KEL-NOACTIVITY")


# ---------------------------------------------------------------------------
# 13c. SPEC-W7-06f: Kalshi v3 fixed-point strings + discovery window URL
# ---------------------------------------------------------------------------


def test_discover_kalshi_markets_accepts_v3_fixed_point_strings():
    close_iso = (NOW + timedelta(days=5)).isoformat()

    def market(ticker, **activity):
        payload = {
            "ticker": ticker,
            "status": "open",
            "title": f"Will {ticker} happen?",
            "close_time": close_iso,
        }
        payload.update(activity)
        return payload

    # Exact Kalshi v3.39.0 live-schema rows: every metric is a fixed-point
    # decimal string and legacy integer keys are absent.
    payload = {
        "markets": [
            market(
                "KEL-V3-HIGH",
                volume_24h_fp="2646.43",
                open_interest_fp="1302836.71",
                volume_fp="5000.00",
                liquidity_dollars="1200.50",
            ),
            market(
                "KEL-V3-SECOND",
                volume_24h_fp="2646.43",
                open_interest_fp="2000.00",
                volume_fp="9000.00",
                liquidity_dollars="50.00",
            ),
            market(
                "KEL-V3-MIXED",
                volume_24h=10,
                volume_24h_fp="200.00",
            ),
            market("KEL-V3-LEGACY", volume_24h=100, open_interest=5, volume=500),
            market("KEL-V3-OI", volume_24h_fp="0.00", open_interest_fp="7.00"),
            market(
                "KEL-V3-DEAD",
                volume_24h_fp="0.00",
                open_interest_fp="0.00",
                volume_fp="0.00",
                liquidity_dollars="0.00",
            ),
            market("KEL-V3-BAD-TEXT", volume_24h_fp="bad"),
            market("KEL-V3-NAN", open_interest_fp="nan"),
            market("KEL-V3-INF", volume_fp="inf"),
            market("KEL-V3-NEGATIVE", volume_fp="-5.00"),
            market("KEL-V3-BLANK", liquidity_dollars=""),
            market("KEL-V3-BOOL", volume_24h=True),
            market("KEL-V3-NONE", open_interest_fp=None),
        ]
    }
    assert runner._market_activity(payload["markets"][0]) == {
        "volume_24h": 2646.43,
        "volume": 5000.0,
        "open_interest": 1302836.71,
        "liquidity": 1200.5,
    }
    seen_urls: list[str] = []

    def kalshi_transport(url, timeout):
        assert runner.validate_kalshi_url(url) == url
        seen_urls.append(url)
        return payload

    tickers = runner.discover_kalshi_markets(
        transport=kalshi_transport,
        now=NOW,
        limit=15,
        max_horizon_days=7,
    )
    assert tickers == (
        "KEL-V3-HIGH",
        "KEL-V3-SECOND",
        "KEL-V3-MIXED",
        "KEL-V3-LEGACY",
        "KEL-V3-OI",
    )
    for dead in (
        "KEL-V3-DEAD",
        "KEL-V3-BAD-TEXT",
        "KEL-V3-NAN",
        "KEL-V3-INF",
        "KEL-V3-NEGATIVE",
        "KEL-V3-BLANK",
        "KEL-V3-BOOL",
        "KEL-V3-NONE",
    ):
        assert dead not in tickers

    query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen_urls[0]).query)
    assert query["status"] == ["open"]
    assert query["mve_filter"] == ["exclude"]
    assert int(query["min_close_ts"][0]) == int(NOW.timestamp())
    assert int(query["max_close_ts"][0]) == int(
        (NOW + timedelta(days=7)).timestamp()
    )
    assert query["limit"] == ["100"]


# ---------------------------------------------------------------------------
# 14. SPEC-W7-06d: live-mode run_once auto-discovers without duplication
# ---------------------------------------------------------------------------


def test_live_mode_run_once_auto_discovers_pm_and_kalshi_without_duplication(tmp_path):
    models = tmp_path / "models"
    later = NOW + timedelta(hours=1)
    valid_iso = (NOW + timedelta(days=10)).isoformat()
    kalshi_close_iso = (NOW + timedelta(days=7)).isoformat()
    gamma_payload = [
        {
            "id": "live-m1",
            "question": "Will live one resolve yes?",
            "description": "YES if live one resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": '["yes-live-1", "no-live-1"]',
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "outcomePrices": ["0.99"],
            "bestBid": 0.99,
            "bestAsk": 0.99,
            "category": "economics",
        },
        {
            "id": "live-m2",
            "question": "Will live two resolve yes?",
            "resolutionSource": "YES if live two resolves yes.",
            "endDate": valid_iso,
            "clobTokenIds": ["yes-live-2", "no-live-2"],
            "active": True,
            "closed": False,
            "enableOrderBook": True,
            "outcomePrices": ["0.98"],
            "bestBid": 0.98,
            "bestAsk": 0.98,
            "category": "economics",
        },
    ]
    kalshi_payload = {
        "markets": [
            {
                "ticker": "KEL-A",
                "status": "open",
                "title": "Kalshi A?",
                "close_time": kalshi_close_iso,
                "volume_24h": 1000,
            },
            {
                "ticker": "KEL-B",
                "status": "active",
                "title": "Kalshi B?",
                "expiration_time": kalshi_close_iso,
                "open_interest": 500,
            },
            {
                "ticker": "KEL-CLOSED",
                "status": "closed",
                "title": "Kalshi closed?",
                "close_time": kalshi_close_iso,
            },
        ]
    }
    current = {"at": NOW}
    gamma_calls: list[str] = []
    kalshi_calls: list[str] = []

    def gamma_transport(url, timeout):
        assert runner.validate_polymarket_url(url) == url
        gamma_calls.append(url)
        return {"data": gamma_payload}

    def kalshi_transport(url, timeout):
        assert runner.validate_kalshi_url(url) == url
        kalshi_calls.append(url)
        return kalshi_payload

    def pm_fetcher(market):
        at = current["at"]
        if at == NOW:
            bid, ask = 0.35, 0.40
        else:
            bid, ask = 0.30, 0.35
        return runner.BookSnapshot(
            venue="polymarket",
            market_id=market.market_id,
            exchange_ts=at,
            received_at=at,
            bids=((bid, 1000.0),),
            asks=((ask, 1000.0),),
            checksum=f"live:{market.market_id}:{at.isoformat()}",
            raw_hash=f"live:{market.market_id}:{at.isoformat()}",
        )

    def kalshi_fetcher(ticker):
        at = current["at"]
        return runner.BookSnapshot(
            venue="kalshi",
            market_id=ticker,
            exchange_ts=at,
            received_at=at,
            bids=((0.40, 500.0),),
            asks=((0.45, 500.0),),
            checksum=f"live-k:{ticker}:{at.isoformat()}",
            raw_hash=f"live-k:{ticker}:{at.isoformat()}",
        )

    def blind_estimator(meta):
        allowed_attrs = {
            "market_id",
            "question",
            "resolution_rules",
            "close_time",
            "cluster_id",
            "yes_token_id",
            "no_token_id",
            "category",
            "ambiguous_rules",
        }
        assert set(vars(meta).keys()) <= allowed_attrs
        assert not hasattr(meta, "outcomePrices")
        return (0.90, 0.10, "live-test-model")

    flat = _FlatHlCollector(NOW)
    summary1 = runner.run_once(
        models_dir=models,
        dry_run_fixtures=False,
        now=NOW,
        hl_collector=flat,
        gamma_transport=gamma_transport,
        kalshi_markets_transport=kalshi_transport,
        pm_fetcher=pm_fetcher,
        kalshi_fetcher=kalshi_fetcher,
        blind_estimator=blind_estimator,
        max_pm_markets=20,
        max_kalshi_markets=15,
    )
    assert summary1["hl"]["status"] == "ok"
    assert summary1["pm"]["status"] == "ok"
    assert summary1["pm"]["pm_snapshots"] == 2
    assert summary1["pm"]["kalshi_snapshots"] == 2
    assert summary1["pm"]["positions_opened"] == 2
    assert len(gamma_calls) == 1 and len(kalshi_calls) == 1
    state1 = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state1["pm"]["maker_fills_checked"] == 0
    assert set(state1["pm"]["pending_maker_orders"]) == {"live-m1", "live-m2"}
    grad1 = json.loads((models / "graduation_inputs.json").read_text(encoding="utf-8"))[
        "engines"
    ]
    assert grad1["1A"]["fill_integrity"] is None
    conn = sqlite3.connect(str(models / "polymarket_positions.db"))
    pos1 = conn.execute("SELECT COUNT(*) FROM _positions").fetchone()[0]
    conn.close()
    assert pos1 == 2
    blind1 = len(
        (models / "polymarket_blind_log.jsonl").read_text(encoding="utf-8").splitlines()
    )
    assert blind1 == 2

    current["at"] = later
    summary2 = runner.run_once(
        models_dir=models,
        dry_run_fixtures=False,
        now=later,
        hl_collector=flat,
        gamma_transport=gamma_transport,
        kalshi_markets_transport=kalshi_transport,
        pm_fetcher=pm_fetcher,
        kalshi_fetcher=kalshi_fetcher,
        blind_estimator=blind_estimator,
        max_pm_markets=20,
        max_kalshi_markets=15,
    )
    assert summary2["pm"]["blind_estimates"] == 0
    assert summary2["pm"]["positions_opened"] == 0
    assert summary2["pm"]["pm_snapshots"] == 2
    assert len(gamma_calls) == 2 and len(kalshi_calls) == 2
    state2 = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state2["pm"]["maker_fills_checked"] == 2
    grad2 = json.loads((models / "graduation_inputs.json").read_text(encoding="utf-8"))[
        "engines"
    ]
    assert grad2["1A"]["fill_integrity"] == pytest.approx(1.0)
    conn2 = sqlite3.connect(str(models / "polymarket_positions.db"))
    pos2 = conn2.execute("SELECT COUNT(*) FROM _positions").fetchone()[0]
    conn2.close()
    assert pos2 == pos1
    blind2 = len(
        (models / "polymarket_blind_log.jsonl").read_text(encoding="utf-8").splitlines()
    )
    assert blind2 == blind1

    def failing_gamma(url, timeout):
        raise RuntimeError("gamma discovery down")

    current["at"] = later + timedelta(hours=1)
    summary3 = runner.run_once(
        models_dir=models,
        dry_run_fixtures=False,
        now=current["at"],
        hl_collector=flat,
        gamma_transport=failing_gamma,
        kalshi_markets_transport=kalshi_transport,
        pm_fetcher=pm_fetcher,
        kalshi_fetcher=kalshi_fetcher,
        blind_estimator=blind_estimator,
        max_pm_markets=20,
        max_kalshi_markets=15,
    )
    assert summary3["hl"]["status"] == "ok"
    state3 = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state3["venue_errors"]["polymarket_discovery"] >= 1
    assert (models / "graduation_inputs.json").is_file()


# ---------------------------------------------------------------------------
# SPEC-W7-07k: HL verbatim + 3-strike cooldown; Kalshi empty-book skip
# ---------------------------------------------------------------------------


def _w707k_snapshot(coin: str, mark: float):
    from src.intel.recorder import BookSnapshot

    book = BookSnapshot(
        venue="hyperliquid",
        market_id=coin,
        exchange_ts=NOW,
        received_at=NOW,
        bids=((mark - 1.0, 1000.0),),
        asks=((mark + 1.0, 1000.0),),
        checksum="c" * 64,
        raw_hash="a" * 64,
    )
    return runner.HlMarketSnapshot(
        symbol=coin,
        exchange_ts=NOW,
        received_at=NOW,
        clock_skew_seconds=0.0,
        clock_skew_flagged=False,
        mark_price=mark,
        mid_price=mark,
        bid=mark - 1.0,
        ask=mark + 1.0,
        funding_hourly=0.25 / 8760.0,
        funding_apr=0.25,
        open_interest=100000.0,
        book=book,
    )


def _w707k_trending_candles():
    closes = [100.0 * (1.003) ** i for i in range(70)]
    return [
        {"high": close * 1.005, "low": close * 0.995, "close": close}
        for close in closes
    ]


class _W707kIsolatedCollector:
    def __init__(self):
        self.snapshot_coins: list[str] = []
        self.funding_coins: list[str] = []
        self.candle_coins: list[str] = []

    def discover_liquid_coins(self, min_oi_usd=5_000_000.0):
        return ("BTC", "ETH", "SOL", "HYPE", "kPEPE")

    def fetch_snapshots_isolated(self, symbols):
        self.snapshot_coins.extend(list(symbols))
        healthy = []
        errors: dict[str, str] = {}
        for coin in symbols:
            if coin == "kPEPE":
                errors[coin] = "RuntimeError: kPEPE book down"
            else:
                healthy.append(_w707k_snapshot(coin, 100.0))
        return (tuple(healthy), errors)

    def fetch_snapshots(self, symbols=("BTC",)):
        healthy, errors = self.fetch_snapshots_isolated(
            tuple(symbols),
        )
        if errors:
            raise RuntimeError(f"isolated errors: {sorted(errors)}")
        return healthy

    def fetch_funding_history(self, coin, start_ms, end_ms):
        self.funding_coins.append(str(coin))
        return tuple(
            runner.FundingHistoryPoint(
                coin=coin,
                time_ms=end_ms - (79 - index) * 3_600_000,
                funding_rate=0.25 / 8760.0,
            )
            for index in range(80)
        )

    def fetch_spot_market_prices(self):
        return {
            "BTC": 99.0,
            "ETH": 99.0,
            "SOL": 99.0,
            "HYPE": 99.0,
            "kPEPE": 0.5,
        }

    def fetch_candles(self, coin, interval="1d", start_ms=None, end_ms=None):
        self.candle_coins.append(str(coin))
        return tuple(_w707k_trending_candles())


def test_w7_07k_hl_verbatim_and_3_strike_1h_cooldown(tmp_path):
    models = tmp_path / "models"
    fake = _W707kIsolatedCollector()
    state = runner.load_runner_state(models)
    baseline_venue = int(state["venue_errors"]["hyperliquid"])
    # 1/5 = 20% failures: below the 25% venue-wide bar, no venue error.
    for hour in (0, 1, 2):
        summary = runner.run_hl_cycle(
            models_dir=models,
            state=state,
            now=NOW + timedelta(hours=hour),
            collector=fake,
        )
        assert summary["status"] == "ok", summary
        assert summary["snapshots"] == 4, summary
        assert "kPEPE" in summary["coin_errors"]
        assert state["hl"]["coin_failures"]["kPEPE"] == hour + 1
        assert state["venue_errors"]["hyperliquid"] == baseline_venue
    assert "kPEPE" in state["hl"]["coin_cooldowns"]
    # Verbatim wire coins reach funding/candle collectors (never KPEPE).
    assert "kPEPE" not in fake.funding_coins  # kPEPE never reached funding (no snapshot)
    assert "kPEPE" in fake.candle_coins  # candles attempted while kPEPE active
    assert "KPEPE" not in fake.candle_coins
    assert "KPEPE" not in fake.snapshot_coins
    # 4th cycle inside the hour: kPEPE is skipped, not attempted.
    fake.snapshot_coins.clear()
    fake.candle_coins.clear()
    summary4 = runner.run_hl_cycle(
        models_dir=models,
        state=state,
        now=NOW + timedelta(hours=2, minutes=30),
        collector=fake,
    )
    assert summary4["status"] == "ok", summary4
    assert summary4["skipped_coins"] == ["kPEPE"]
    assert state["hl"]["skipped_coins"]["kPEPE"] == 1
    assert "kPEPE" not in fake.snapshot_coins
    assert "kPEPE" not in fake.candle_coins
    assert summary4["snapshots"] == 4
    assert state["venue_errors"]["hyperliquid"] == baseline_venue
    # After expiry (past NOW+3h cooldown) it auto-reprobes.
    summary5 = runner.run_hl_cycle(
        models_dir=models,
        state=state,
        now=NOW + timedelta(hours=3, minutes=10),
        collector=fake,
    )
    assert summary5["status"] == "ok", summary5
    assert summary5["skipped_coins"] == []
    assert state["hl"]["coin_failures"]["kPEPE"] == 4


def test_w7_07k_hl_25pct_failure_rate_triggers_venue_error(tmp_path):
    class FourCoinCollector:
        def discover_liquid_coins(self, min_oi_usd=5_000_000.0):
            return ("BTC", "ETH", "SOL", "kPEPE")

        def fetch_snapshots_isolated(self, symbols):
            healthy = [
                _w707k_snapshot(coin, 100.0)
                for coin in symbols
                if coin != "kPEPE"
            ]
            return (tuple(healthy), {"kPEPE": "RuntimeError: boom"})

        def fetch_funding_history(self, coin, start_ms, end_ms):
            return tuple(
                runner.FundingHistoryPoint(
                    coin=coin,
                    time_ms=end_ms - (79 - index) * 3_600_000,
                    funding_rate=0.25 / 8760.0,
                )
                for index in range(80)
            )

        def fetch_spot_market_prices(self):
            return {"BTC": 99.0, "ETH": 99.0, "SOL": 99.0, "kPEPE": 0.5}

        def fetch_candles(self, coin, interval="1d", start_ms=None, end_ms=None):
            return tuple(_w707k_trending_candles())

    models = tmp_path / "models"
    state = runner.load_runner_state(models)
    before = int(state["venue_errors"]["hyperliquid"])
    summary = runner.run_hl_cycle(
        models_dir=models,
        state=state,
        now=NOW,
        collector=FourCoinCollector(),
    )
    assert summary["status"] == "ok", summary
    assert summary["coins"] == ["BTC", "ETH", "SOL", "kPEPE"]
    assert summary["snapshots"] == 3
    # 1/4 = 25% failures: venue-wide error fires once.
    assert int(state["venue_errors"]["hyperliquid"]) == before + 1


def test_w7_07k_kalshi_empty_book_skipped_without_venue_error(tmp_path):
    models = tmp_path / "models"
    state = runner.load_runner_state(models)
    before_venue = int(state["venue_errors"]["kalshi"])
    before_cycle = int(state["last_cycle_venue_errors"]["kalshi"])

    def empty_fetcher(ticker):
        raise ValueError("orderbook payload has no visible depth")

    runner.run_pm_cycle(
        models_dir=models,
        state=state,
        now=NOW,
        kalshi_tickers=("KEL-EMPTY",),
        kalshi_fetcher=empty_fetcher,
    )
    assert int(state["kalshi"]["empty_books_skipped"]) == 1
    assert int(state["venue_errors"]["kalshi"]) == before_venue
    assert int(state["last_cycle_venue_errors"]["kalshi"]) == before_cycle

    def http_fetcher(ticker):
        raise RuntimeError("kalshi http 503")

    runner.run_pm_cycle(
        models_dir=models,
        state=state,
        now=NOW + timedelta(minutes=5),
        kalshi_tickers=("KEL-ERR",),
        kalshi_fetcher=http_fetcher,
    )
    assert int(state["venue_errors"]["kalshi"]) == before_venue + 1
    assert int(state["kalshi"]["empty_books_skipped"]) == 1
