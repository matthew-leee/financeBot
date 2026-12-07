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
