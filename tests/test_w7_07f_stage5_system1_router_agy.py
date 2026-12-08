"""SPEC-W7-07f Stage 5 offline tests: System 1 checker, catalyst verdicts,
capital router wiring, and AgyClient executable fast-check (100% offline).

Every artifact (ledgers, DBs, state files) lives under ``tmp_path``; no
network calls, no broker/venue orders, no secrets printed or committed.
"""
from __future__ import annotations

import inspect
import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

UTC = timezone.utc
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
MODEL = "~perplexity/pplx-decider-latest"


# ---------------------------------------------------------------------------
# 1. Client key resolution
# ---------------------------------------------------------------------------


def test_resolve_openrouter_key_order_and_openai_fallback(monkeypatch):
    import config
    from src.system1.client import SystemOneError, resolve_openrouter_api_key

    monkeypatch.setattr(config, "LLM_API_KEY_ENV", "CUSTOM_KEY", raising=False)
    # OPENROUTER wins over both fallbacks.
    assert resolve_openrouter_api_key(
        {"OPENROUTER_API_KEY": "sk-or-1", "CUSTOM_KEY": "ck", "OPENAI_API_KEY": "oa"}
    ) == "sk-or-1"
    # Configured fallback next.
    assert resolve_openrouter_api_key({"CUSTOM_KEY": "ck", "OPENAI_API_KEY": "oa"}) == "ck"
    # Explicit OPENAI fallback when configured name differs.
    assert resolve_openrouter_api_key({"OPENAI_API_KEY": "oa"}) == "oa"
    # Blank/whitespace primary falls through.
    assert resolve_openrouter_api_key({"OPENROUTER_API_KEY": "  ", "OPENAI_API_KEY": "oa"}) == "oa"
    # Fail closed, never leaking a value.
    with pytest.raises(SystemOneError) as excinfo:
        resolve_openrouter_api_key({})
    assert "sk-" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# 2. TriggerController
# ---------------------------------------------------------------------------


def _gate_event(event_id="ev-1", symbol="AAPL", available=None):
    return {
        "event_id": event_id,
        "available_at": available or (NOW - timedelta(hours=1)),
        "symbol": symbol,
        "gate_passed": True,
        "title": "Real 8-K",
    }


def test_trigger_controller_naive_or_missing_now_fails_closed():
    from src.system1.triggers import TriggerController, TriggerReason

    ctl = TriggerController()
    empty = ctl(symbol="AAPL", now=datetime(2026, 12, 8, 12, 0))  # naive
    assert empty.triggers == () and empty.dropped == ()
    assert empty.counts_by_reason == {r.value: 0 for r in TriggerReason}
    assert ctl(symbol="AAPL", now=None).triggers == ()
    # Zero-polling: no event/threshold/invalidation -> empty.
    assert ctl(symbol="AAPL", now=NOW, positions={"AAPL": {"weight": 0.1}}).triggers == ()


def test_trigger_controller_material_event_state_and_dedup():
    from src.system1.triggers import TriggerController

    ctl = TriggerController()
    event = _gate_event()
    result = ctl(events=[event], positions={"AAPL": {"weight": 0.1}}, now=NOW)
    assert len(result.triggers) == 1 and result.triggers[0].event_id == "ev-1"
    assert "ev-1" in ctl.last_seen_event_ids
    assert ctl.recent_call_timestamps["AAPL"] == [NOW]
    # Explicit events must not advance last_run.
    assert ctl.last_run is None
    # Same event again -> deduplicated, zero new triggers.
    assert ctl(events=[event], positions={"AAPL": {"weight": 0.1}}, now=NOW).triggers == ()


def test_trigger_controller_loader_and_store_advance_last_run_and_fail_closed():
    from src.system1.triggers import TriggerController

    event = _gate_event("ev-loader")
    ctl = TriggerController(events_loader=lambda now: [event])
    result = ctl(positions={"AAPL": {"weight": 0.1}}, now=NOW)
    assert len(result.triggers) == 1
    assert ctl.last_run == NOW

    class _Store:
        def events_as_of(self, as_of):
            return (_gate_event("ev-store"),)

    ctl2 = TriggerController(store=_Store())
    assert len(ctl2(positions={"AAPL": {"weight": 0.1}}, now=NOW).triggers) == 1
    assert ctl2.last_run == NOW

    class _BrokenStore:
        def events_as_of(self, as_of):
            raise RuntimeError("store down")

    ctl3 = TriggerController(store=_BrokenStore())
    assert ctl3(positions={"AAPL": {"weight": 0.1}}, now=NOW).triggers == ()


def test_trigger_controller_breakdown_extraction_dict_and_object():
    from src.system1.triggers import TriggerController

    ctl = TriggerController()
    result = ctl(
        symbol="AAPL",
        breakdown={"expected_edge_bps": 15.0, "required_hurdle_bps": 15.0},
        now=NOW,
    )
    assert any(t.reason.value == "candidate_threshold" for t in result.triggers)

    ctl2 = TriggerController()
    result2 = ctl2(
        symbol="MSFT",
        breakdown=SimpleNamespace(gross_edge_bps=20.0, total_cost_bps=20.0),
        now=NOW,
    )
    assert any(t.symbol == "MSFT" for t in result2.triggers)

    # Non-finite / missing fields fail closed (no extraction).
    ctl3 = TriggerController()
    result3 = ctl3(
        symbol="AAPL",
        breakdown={"expected_edge_bps": float("nan"), "required_hurdle_bps": 15.0},
        now=NOW,
    )
    assert result3.triggers == ()


def test_trigger_controller_rate_cap_dropped_not_counted():
    from src.system1.triggers import TriggerController

    ctl = TriggerController(max_calls_per_symbol_per_hour=1)
    ctl.recent_call_timestamps["AAPL"] = [NOW]
    result = ctl(events=[_gate_event()], positions={"AAPL": {"weight": 0.1}}, now=NOW)
    assert result.triggers == ()
    assert result.dropped and result.dropped[0][1] == "rate_cap_symbol_hour"
    # Dropped triggers must not add seen ids / timestamps.
    assert "ev-1" not in ctl.last_seen_event_ids
    assert ctl.recent_call_timestamps["AAPL"] == [NOW]


def test_trigger_controller_bounded_seen_ids():
    from src.system1.triggers import Trigger, TriggerController, TriggerReason

    ctl = TriggerController(max_seen_event_ids=2)
    for idx in range(3):
        ctl(
            now=NOW,
            manual_triggers=[
                Trigger(reason=TriggerReason.MANUAL, symbol="AAPL", event_id=f"e{idx}", detail={})
            ],
        )
    assert len(ctl.last_seen_event_ids) <= 2


# ---------------------------------------------------------------------------
# 3. ReliabilityCalibrator
# ---------------------------------------------------------------------------


def _passing_report(*, rubric="catalyst_authenticity", kappa=1.0):
    from src.system1.calibration import CalibrationSample, evaluate_calibration
    from src.system1.rubrics import RUBRIC_VERSION

    start = NOW - timedelta(days=20)
    end = NOW - timedelta(days=1)
    generated = NOW - timedelta(hours=12)
    samples = []
    for seq in range(260):
        want_true = seq % 2 == 0
        samples.append(
            CalibrationSample(
                rubric_id=rubric,
                rubric_version=RUBRIC_VERSION,
                model_id=MODEL,
                decision_time=start + timedelta(hours=seq),
                decision="authentic" if want_true else "not_authentic",
                p_best=0.95 if want_true else 0.05,
                outcome_correct=want_true,
            )
        )
    return evaluate_calibration(
        samples,
        rubric_id=rubric,
        rubric_version=RUBRIC_VERSION,
        model_id=MODEL,
        out_of_sample=True,
        eval_window=(start, end),
        generated_at=generated,
        kappa=kappa,
        bootstrap=50,
        seed=42,
    )


def test_reliability_calibrator_status_and_readonly(tmp_path):
    from src.system1.calibration import ReliabilityCalibrator

    missing = tmp_path / "missing.db"
    calibrator = ReliabilityCalibrator(store_path=missing)
    counts = calibrator.status_summary()
    assert counts["catalyst_authenticity"] == 0
    assert not missing.exists()  # never creates a store file

    report = _passing_report()
    store = tmp_path / "cal.jsonl"
    rows = []
    # Rebuild raw rows matching the passing report samples.
    from src.system1.calibration import load_calibration_samples

    # Write a small labeled store directly.
    for idx in range(5):
        rows.append(
            {
                "rubric_id": "catalyst_authenticity",
                "rubric_version": report.rubric_version,
                "model_id": MODEL,
                "decision_time": (NOW - timedelta(days=2, hours=idx)).isoformat(),
                "decision": "authentic",
                "p_best": 0.9,
                "outcome_correct": True,
            }
        )
    store.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    calibrator2 = ReliabilityCalibrator(store_path=store)
    assert calibrator2.status_summary()["catalyst_authenticity"] == 5
    # Store-loaded report is OOS=False, so sizing stays locked at 1.0.
    loaded = calibrator2.report_for("catalyst_authenticity", now=NOW)
    assert loaded is not None and loaded.out_of_sample is False
    assert calibrator2.entry_size_multiplier(
        rubric_id="catalyst_authenticity", p_best=0.95, now=NOW
    ) == 1.0
    assert load_calibration_samples is not None  # imported for store round-trip sanity


def test_reliability_calibrator_injected_report_unlocks_and_exit_locks():
    from src.system1.calibration import ReliabilityCalibrator

    report = _passing_report(kappa=1.0)
    calibrator = ReliabilityCalibrator(reports={"catalyst_authenticity": report})
    assert calibrator.report_for("catalyst_authenticity", now=NOW) is report
    multiplier = calibrator.entry_size_multiplier(
        rubric_id="catalyst_authenticity", p_best=0.80, now=NOW
    )
    assert multiplier == pytest.approx(1.2)
    assert calibrator.entry_size_multiplier(
        rubric_id="catalyst_authenticity", p_best=0.80, now=NOW, is_exit=True
    ) == 1.0
    # Naive now fails closed.
    assert calibrator.entry_size_multiplier(
        rubric_id="catalyst_authenticity", p_best=0.80, now=datetime(2026, 12, 8)
    ) == 1.0


# ---------------------------------------------------------------------------
# 4. SystemOneEntryGate catalyst + sizing
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self, probs=None, error=None):
        self.calls = 0
        self.probs = probs or {
            "bullish_catalyst": 0.8,
            "bearish_catalyst": 0.1,
            "abstain": 0.1,
            "authentic": 0.8,
            "not_authentic": 0.1,
        }
        self.error = error

    def decide(self, req):
        self.calls += 1
        if self.error is not None:
            raise self.error
        probs = {k: v for k, v in self.probs.items() if k in req.choices}
        choice = max(probs, key=probs.get)
        return SimpleNamespace(
            choice=choice, choice_probabilities=probs, model_id=MODEL, confidence=None
        )


class _FakeKill:
    def __init__(self, engaged=False):
        self.engaged = engaged

    def is_engaged(self):
        return self.engaged


def test_gate_evaluate_catalyst_kill_first_and_caching():
    from src.system1.rubrics import SystemOneEntryGate

    client = _FakeClient()
    gate = SystemOneEntryGate(client=client, kill_switch=_FakeKill(engaged=True))
    verdict = gate.evaluate_catalyst(
        rubric_id="catalyst_direction", state={"symbol": "AAPL"}, event_id="ev-1", now=NOW
    )
    assert verdict.action == "abstain" and verdict.reason == "kill_switch"
    assert client.calls == 0

    gate2 = SystemOneEntryGate(client=client, kill_switch=_FakeKill())
    v1 = gate2.evaluate_catalyst(
        rubric_id="catalyst_direction", state={"symbol": "AAPL"}, event_id="ev-1", now=NOW
    )
    assert v1.decision == "bullish_catalyst" and client.calls == 1
    v2 = gate2.evaluate_catalyst(
        rubric_id="catalyst_direction", state={"symbol": "AAPL"}, event_id="ev-1", now=NOW
    )
    assert v2 is v1 and client.calls == 1  # cached, no re-spend


def test_gate_evaluate_catalyst_client_error_not_cached():
    from src.system1.rubrics import SystemOneEntryGate

    client = _FakeClient(error=RuntimeError("boom"))
    gate = SystemOneEntryGate(client=client, kill_switch=_FakeKill())
    v1 = gate.evaluate_catalyst(
        rubric_id="catalyst_direction", state={}, event_id="ev-err", now=NOW
    )
    assert v1.reason.startswith("client_error:")
    v2 = gate.evaluate_catalyst(
        rubric_id="catalyst_direction", state={}, event_id="ev-err", now=NOW
    )
    assert client.calls == 2 and v2.reason.startswith("client_error:")


def test_gate_entry_size_multiplier_fail_closed_and_clamp():
    from src.system1.rubrics import RubricVerdict, SystemOneEntryGate

    allow = RubricVerdict(
        rubric_id="catalyst_direction",
        rubric_version="1.0.0",
        decision="bullish_catalyst",
        raw_choice="bullish_catalyst",
        probabilities={"bullish_catalyst": 0.8, "bearish_catalyst": 0.1, "abstain": 0.1},
        p_best=0.8,
        action="allow",
        resolved_entity_id=None,
        model_id=MODEL,
        event_id="e1",
        reason="decision:bullish_catalyst",
    )
    abstain = RubricVerdict(
        rubric_id="catalyst_direction",
        rubric_version="1.0.0",
        decision="abstain",
        raw_choice=None,
        probabilities={},
        p_best=0.0,
        action="abstain",
        resolved_entity_id=None,
        model_id=MODEL,
        event_id="e1",
        reason="model_abstain",
    )

    class _Cal:
        def __init__(self, value=1.4):
            self.value = value

        def entry_size_multiplier(self, **kwargs):
            return self.value

    gate = SystemOneEntryGate(client=_FakeClient(), calibrator=_Cal())
    assert gate.entry_size_multiplier(allow, now=NOW) == pytest.approx(1.4)
    assert gate.entry_size_multiplier(abstain, now=NOW) == 1.0
    assert gate.entry_size_multiplier(None, now=NOW) == 1.0
    assert gate.entry_size_multiplier(allow, now=NOW, is_exit=True) == 1.0
    assert SystemOneEntryGate(client=_FakeClient()).entry_size_multiplier(allow, now=NOW) == 1.0

    class _BadCal:
        def entry_size_multiplier(self, **kwargs):
            raise RuntimeError("cal down")

    assert SystemOneEntryGate(client=_FakeClient(), calibrator=_BadCal()).entry_size_multiplier(
        allow, now=NOW
    ) == 1.0
    assert SystemOneEntryGate(client=_FakeClient(), calibrator=_Cal(9.9)).entry_size_multiplier(
        allow, now=NOW
    ) == 1.5
    assert SystemOneEntryGate(client=_FakeClient(), calibrator=_Cal(0.1)).entry_size_multiplier(
        allow, now=NOW
    ) == 0.5


# ---------------------------------------------------------------------------
# 5. run_bot.build_system1_gate + run_dual wiring
# ---------------------------------------------------------------------------


def test_build_system1_gate_disabled_creates_nothing(tmp_path):
    import run_bot

    ledger_path = tmp_path / "ledger.db"
    gate = run_bot.build_system1_gate(
        enabled=False, ledger_path=str(ledger_path), kill_file_path=str(tmp_path / "kill")
    )
    assert gate is None
    assert not ledger_path.exists()


def test_build_system1_gate_enabled_and_invalid_budget(tmp_path, monkeypatch):
    import config
    import run_bot
    from src.system1.calibration import ReliabilityCalibrator
    from src.system1.triggers import TriggerController

    fake_client = _FakeClient()
    gate = run_bot.build_system1_gate(
        enabled=True,
        ledger_path=str(tmp_path / "ledger.db"),
        kill_file_path=str(tmp_path / "kill"),
        daily_budget_usd=Decimal("0.05"),
        client=fake_client,
    )
    assert gate is not None
    assert gate.client is fake_client
    assert isinstance(gate.triggers_provider, TriggerController)
    assert isinstance(gate.calibrator, ReliabilityCalibrator)
    assert gate.model_id == config.SYSTEM1_MODEL
    assert (tmp_path / "ledger.db").is_file()

    # Invalid budget fails closed to None.
    assert run_bot.build_system1_gate(
        enabled=True,
        ledger_path=str(tmp_path / "ledger2.db"),
        kill_file_path=str(tmp_path / "kill2"),
        daily_budget_usd="not-a-number",
        client=fake_client,
    ) is None

    monkeypatch.setattr(config, "SYSTEM1_ENABLED", False, raising=False)
    assert run_bot.build_system1_gate(ledger_path=str(tmp_path / "ledger3.db")) is None
    monkeypatch.setattr(config, "SYSTEM1_ENABLED", True, raising=False)
    gate2 = run_bot.build_system1_gate(
        ledger_path=str(tmp_path / "ledger4.db"),
        kill_file_path=str(tmp_path / "kill4"),
        client=fake_client,
    )
    assert gate2 is not None


def test_run_dual_wires_system1_gate():
    import run_bot

    source = inspect.getsource(run_bot.run_dual)
    assert "build_system1_gate(feature_store=feature_store)" in source
    assert "system1_gate=system1_gate" in source


# ---------------------------------------------------------------------------
# 6. TacticalExecutor catalyst verdicts
# ---------------------------------------------------------------------------


def _valid_registry():
    class _Reg:
        def verify(self, required_roles):
            return None

    return _Reg()


def _make_executor(tmp_path, *, system1_gate=None, intel_db=None, **kwargs):
    from src.fifo import FIFOInventory
    from src.guardrails import RiskLimits, RiskStateMachine
    from src.portfolio_manager import PortfolioManager
    from src.tactical_executor import TacticalExecutor
    from tests.conftest import MockBroker

    from src.data import FeatureSnapshot

    class _Store:
        def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
            rows = {
                sym: {
                    "last_price": 100.0,
                    "price_age_seconds": 0.0,
                    "bid": 99.95,
                    "ask": 100.05,
                    "quote_age_seconds": 0.0,
                    "spread_bps": 5.0,
                    "vwap_distance": 0.0,
                    "order_flow_imbalance": 0.0,
                    "volume_percentile": 0.5,
                    "atr_14": 2.0,
                }
                for sym in symbols
            }
            return FeatureSnapshot(
                frame=pd.DataFrame.from_dict(rows, orient="index"),
                as_of=as_of,
                horizon="intraday",
                lineage={},
            )

    broker = MockBroker(equity=10000.0, cash=10000.0)
    portfolio_manager = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    risk_machine = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    return TacticalExecutor(
        strategist=SimpleNamespace(config=SimpleNamespace(core_universe=("AAPL",))),
        portfolio_manager=portfolio_manager,
        feature_store=_Store(),
        risk_machine=risk_machine,
        broker=broker,
        model_registry=_valid_registry(),
        equity_curve_path=str(tmp_path / "equity_curve.jsonl"),
        system1_gate=system1_gate,
        intel_db_path=str(intel_db) if intel_db is not None else str(tmp_path / "nope.db"),
        digest_briefs_path=str(tmp_path / "briefs.json"),
        sec_market_caps_path=str(tmp_path / "caps.json"),
        **kwargs,
    )


def _write_intel_db(path: Path, *, with_url: bool = True):
    columns = (
        "event_id TEXT, source TEXT, event_time TEXT, available_at TEXT, "
        "entity_ids TEXT, title TEXT, body TEXT, raw TEXT, url TEXT"
        if with_url
        else "event_id TEXT, source TEXT, event_time TEXT, available_at TEXT, "
        "entity_ids TEXT, title TEXT, body TEXT, raw TEXT"
    )
    con = sqlite3.connect(str(path))
    con.execute(f"CREATE TABLE events ({columns})")
    available = (NOW - timedelta(hours=2)).isoformat()
    event_time = (NOW - timedelta(hours=3)).isoformat()
    if with_url:
        con.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "pead-1",
                "sec_8k",
                event_time,
                available,
                json.dumps(["equity:US:AAPL"]),
                "Earnings beat",
                "EPS up",
                json.dumps({"items": ["2.02"], "gap_pct": 5.0, "rvol": 2.5, "opening_stabilized": True}),
                "https://sec.gov/pead-1",
            ),
        )
        con.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "mat-1",
                "sec_8k",
                event_time,
                available,
                json.dumps(["equity:US:AAPL"]),
                "Material deal",
                "Merger announced",
                json.dumps({"items": ["1.01"]}),
                "https://sec.gov/mat-1",
            ),
        )
    else:
        con.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
            (
                "pead-1",
                "sec_8k",
                event_time,
                available,
                json.dumps(["equity:US:AAPL"]),
                "Earnings beat",
                "EPS up",
                json.dumps({"items": ["2.02"], "gap_pct": 5.0, "rvol": 2.5, "opening_stabilized": True}),
            ),
        )
        con.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
            (
                "mat-1",
                "sec_8k",
                event_time,
                available,
                json.dumps(["equity:US:AAPL"]),
                "Material deal",
                "Merger announced",
                json.dumps({"items": ["1.01"]}),
            ),
        )
    con.commit()
    con.close()


class _FakeGate:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def evaluate_catalyst(self, *, rubric_id, state, event_id=None, now=None):
        self.calls.append({"rubric_id": rubric_id, "state": dict(state), "event_id": event_id})
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            decision="bullish_catalyst" if rubric_id == "catalyst_direction" else "authentic",
            p_best=0.82,
            reason="decision:ok",
            action="allow",
        )


def test_executor_pead_and_material_live_verdicts(tmp_path, monkeypatch, capsys):
    import config

    _write_intel_db(tmp_path / "intel.db", with_url=True)
    gate = _FakeGate()
    monkeypatch.setattr(config, "SYSTEM1_ENABLED", True, raising=False)
    executor = _make_executor(tmp_path, system1_gate=gate, intel_db=tmp_path / "intel.db")
    inputs = executor._read_catalyst_inputs(now=NOW)
    printed = capsys.readouterr().out
    assert inputs["pead_payloads"] and inputs["pead_payloads"][0].get("s1_verdict") is not None
    assert inputs["material_8k_payloads"] and inputs["material_8k_payloads"][0].get("s1_verdict") is not None
    rubrics = [c["rubric_id"] for c in gate.calls]
    assert "catalyst_direction" in rubrics and "catalyst_authenticity" in rubrics
    pead_call = next(c for c in gate.calls if c["rubric_id"] == "catalyst_direction")
    assert pead_call["state"]["symbol"] == "AAPL"
    assert pead_call["state"]["event_id"] == "pead-1"
    assert pead_call["state"]["source_url"] == "https://sec.gov/pead-1"
    assert pead_call["state"]["title"] == "Earnings beat"
    mat_call = next(c for c in gate.calls if c["rubric_id"] == "catalyst_authenticity")
    assert mat_call["state"]["event_id"] == "mat-1"
    assert mat_call["state"]["source_url"] == "https://sec.gov/mat-1"
    assert mat_call["state"]["available_at"]
    assert mat_call["state"]["event_time"]
    assert mat_call["state"]["title"] == "Material deal" and mat_call["state"]["body"] == "Merger announced"
    assert "[executor] catalyst pead AAPL: system1 verdict rubric=catalyst_direction" in printed
    assert "p_best=0.820" in printed
    assert "[executor] catalyst material_8k AAPL: system1 verdict rubric=catalyst_authenticity" in printed


def test_executor_catalyst_disabled_and_error_fail_closed(tmp_path, monkeypatch, capsys):
    import config

    _write_intel_db(tmp_path / "intel.db", with_url=False)
    gate = _FakeGate()
    monkeypatch.setattr(config, "SYSTEM1_ENABLED", False, raising=False)
    executor = _make_executor(tmp_path, system1_gate=gate, intel_db=tmp_path / "intel.db")
    inputs = executor._read_catalyst_inputs(now=NOW)
    printed = capsys.readouterr().out
    assert gate.calls == []
    assert inputs["pead_payloads"][0].get("s1_verdict") is None
    assert "[executor] catalyst pead AAPL: System 1 disabled or unavailable; failing closed" in printed
    assert "[executor] catalyst material_8k AAPL: System 1 disabled or unavailable; failing closed" in printed

    # Gate raising: fail closed, log exception type only (never the message/secret).
    gate2 = _FakeGate(error=RuntimeError("super-secret-message"))
    monkeypatch.setattr(config, "SYSTEM1_ENABLED", True, raising=False)
    executor2 = _make_executor(tmp_path, system1_gate=gate2, intel_db=tmp_path / "intel.db")
    inputs2 = executor2._read_catalyst_inputs(now=NOW)
    printed2 = capsys.readouterr().out
    assert inputs2["pead_payloads"][0].get("s1_verdict") is None
    assert "RuntimeError" in printed2 and "super-secret-message" not in printed2


# ---------------------------------------------------------------------------
# 7. AgyClient executable fast-check
# ---------------------------------------------------------------------------


def _agy_request():
    from src.llm.models import ChatRequest

    return ChatRequest(
        model_id="agy/gemini-4-carbon-high",
        messages=(
            {"role": "system", "content": "stable prefix"},
            {"role": "user", "content": "volatile data"},
        ),
        max_tokens=256,
        temperature=0.0,
        response_format={"type": "json_object"},
        json_schema={"type": "object"},
        logprobs=False,
        cache_control=(0,),
        idempotency_key="test-agy-key",
        reasoning_effort=None,
        timeout_seconds=90.0,
    )


def test_agy_missing_and_nonexecutable_fail_fast_without_subprocess(tmp_path, monkeypatch):
    from src.llm.agy_client import AgyClient
    from src.llm.models import AgyClientError

    def _boom(*args, **kwargs):
        raise AssertionError("subprocess.run must not be spawned")

    monkeypatch.setattr(subprocess, "run", _boom)
    missing = AgyClient(agy_bin=str(tmp_path / "agy-missing"))
    with pytest.raises(AgyClientError) as excinfo:
        missing.chat(_agy_request())
    assert "agy binary not found" in str(excinfo.value) and excinfo.value.retryable is True

    noexec = tmp_path / "agy-noexec"
    noexec.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    noexec.chmod(0o644)
    client = AgyClient(agy_bin=str(noexec))
    with pytest.raises(AgyClientError) as excinfo2:
        client.chat(_agy_request())
    assert "agy binary not executable" in str(excinfo2.value)

    bare = AgyClient(agy_bin="agy-definitely-missing-xyz-123")
    with pytest.raises(AgyClientError) as excinfo3:
        bare.chat(_agy_request())
    assert "agy binary not found" in str(excinfo3.value)


def test_agy_custom_runner_preserved_and_executable_path_ok(tmp_path):
    from src.llm.agy_client import AgyClient

    seen = {}

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"result": {"x": 1}})
        stderr = ""

    def runner(cmd, capture_output=True, text=True, timeout=None):
        seen["cmd"] = cmd
        return FakeResult()

    # Custom runner: no executable check, cmd[0] is the configured bin verbatim.
    client = AgyClient(agy_bin="agy", runner=runner)
    resp = client.chat(_agy_request())
    assert seen["cmd"][0] == "agy"
    assert json.loads(resp.content) == {"x": 1}

    # Default runner with a real executable path resolves and is used as cmd[0]
    # (verified via _resolve_and_check_executable directly; no subprocess here).
    exe = tmp_path / "agy"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    default_client = AgyClient(agy_bin=str(exe))
    assert default_client._resolve_and_check_executable() == str(exe)


# ---------------------------------------------------------------------------
# 8. Capital router in venues runner
# ---------------------------------------------------------------------------


def test_resolve_venue_capital_allocation_equity_order_and_fail_closed(tmp_path, monkeypatch):
    import ops.venues_paper_runner as runner

    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.delenv("FINANCEBOT_VIRTUAL_EQUITY_USD", raising=False)

    explicit = runner.resolve_venue_capital_allocation(models_dir=models, equity_usd=11000.0)
    assert explicit["equity_source"] == "explicit" and explicit["equity_usd"] == 11000.0
    assert abs(sum(explicit["weights"].values()) - 1.0) < 1e-9
    for venue, total in explicit["venue_totals"].items():
        assert total <= runner.VENUE_CAPS[venue] + 1e-9

    for bad in (-1.0, 500.0, float("nan"), True, "abc"):
        with pytest.raises(ValueError):
            runner.resolve_venue_capital_allocation(models_dir=models, equity_usd=bad)

    monkeypatch.setenv("FINANCEBOT_VIRTUAL_EQUITY_USD", "5000")
    virtual = runner.resolve_venue_capital_allocation(models_dir=models)
    assert virtual["equity_source"] == "virtual_equity_env" and virtual["equity_usd"] == 5000.0
    monkeypatch.setenv("FINANCEBOT_VIRTUAL_EQUITY_USD", "not-a-number")
    with pytest.raises(ValueError):
        runner.resolve_venue_capital_allocation(models_dir=models)
    monkeypatch.delenv("FINANCEBOT_VIRTUAL_EQUITY_USD")

    default = runner.resolve_venue_capital_allocation(models_dir=models)
    assert default["equity_source"] == "default_paper_bankroll"
    assert default["equity_usd"] == float(runner.PM_EQUITY_USD + runner.HL_CAPITAL_USD)

    (models / "portfolio_state.json").write_text(
        json.dumps({"equity": 3000.0}), encoding="utf-8"
    )
    state_alloc = runner.resolve_venue_capital_allocation(models_dir=models)
    assert state_alloc["equity_source"] == "state_file" and state_alloc["equity_usd"] == 3000.0


def test_resolve_venue_capital_allocation_ledger_and_drawdown_demotion(tmp_path, monkeypatch):
    import ops.venues_paper_runner as runner
    from src.accounting import AccountingLedger, AccountScope

    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.delenv("FINANCEBOT_VIRTUAL_EQUITY_USD", raising=False)
    ledger_path = models / "account_ledger.paper.db"
    ledger = AccountingLedger(
        ledger_path,
        AccountScope("paper", "acct-1"),
        Decimal("10000"),
        NOW,
        empty_start_confirmed=True,
    )
    ledger.close()
    alloc = runner.resolve_venue_capital_allocation(models_dir=models)
    assert alloc["equity_source"] == "alpaca_ledger"
    assert alloc["equity_usd"] >= runner.MIN_EQUITY_USD

    demoted = runner.resolve_venue_capital_allocation(
        models_dir=models, equity_usd=11000.0, drawdowns={"hl_carry": -0.35}
    )
    assert "hl_carry" in demoted["demoted_sleeves"]
    assert demoted["allocations_usd"]["hl_carry"] == 0.0


def test_run_once_routes_capital_and_persists(tmp_path, monkeypatch):
    import ops.venues_paper_runner as runner
    from ops.graduation_gate import load_inputs_document

    monkeypatch.delenv("FINANCEBOT_VIRTUAL_EQUITY_USD", raising=False)
    models = tmp_path / "models"
    summary = runner.run_once(models_dir=models, dry_run_fixtures=True, now=NOW)
    assert "capital_allocation" in summary
    assert summary["capital_allocation"]["equity_source"] == "default_paper_bankroll"
    state_doc = json.loads((models / "venues_runner_state.json").read_text(encoding="utf-8"))
    assert state_doc["capital_allocation"]["equity_usd"] == 11000.0
    grad_doc = json.loads((models / "graduation_inputs.json").read_text(encoding="utf-8"))
    assert grad_doc["capital_allocation"] == state_doc["capital_allocation"]
    # Graduation gate compatibility: engines still parse cleanly.
    engines = load_inputs_document(models / "graduation_inputs.json")
    assert "1A" in engines and "2A" in engines

    with pytest.raises(ValueError):
        runner.run_once(
            models_dir=tmp_path / "models2", dry_run_fixtures=True, now=NOW, equity_usd=-5.0
        )

    # Standalone export computes the allocation when absent.
    models2 = tmp_path / "models3"
    document = runner.export_graduation_inputs(models_dir=models2, now=NOW)
    assert document["capital_allocation"]["equity_usd"] == 11000.0
    assert (models2 / "graduation_inputs.json").is_file()


def test_run_once_demoted_sleeves_pass_zero_through_and_open_zero_entries(
    tmp_path, monkeypatch
):
    """SPEC-W7-07f T5.2: drawdown demotion zeroes sleeves and blocks entries.

    Fixture baseline opens entries (4 carry / 2 PM); with
    ``{"hl_carry": -0.35, "polymarket": -0.35}`` both sleeves must be
    auto-demoted to $0.00, ``run_once`` must pass $0.0 into
    ``run_hl_cycle``/``run_pm_cycle`` (never the defaults), and zero new
    entries must open for them while the surviving sleeve still trades.
    """
    import ops.venues_paper_runner as runner

    monkeypatch.delenv("FINANCEBOT_VIRTUAL_EQUITY_USD", raising=False)

    # Baseline: fixtures open new entries without demotion.
    baseline = runner.run_once(
        models_dir=tmp_path / "baseline", dry_run_fixtures=True, now=NOW
    )
    assert baseline["hl"]["carry_entries"] > 0
    assert baseline["pm"]["positions_opened"] > 0

    # Capture exactly what run_once passes into the venue cycles.
    captured: dict = {}
    real_hl = runner.run_hl_cycle
    real_pm = runner.run_pm_cycle

    def _hl_spy(**kwargs):
        captured["hl"] = dict(kwargs)
        return real_hl(**kwargs)

    def _pm_spy(**kwargs):
        captured["pm"] = dict(kwargs)
        return real_pm(**kwargs)

    monkeypatch.setattr(runner, "run_hl_cycle", _hl_spy)
    monkeypatch.setattr(runner, "run_pm_cycle", _pm_spy)

    demoted_run = runner.run_once(
        models_dir=tmp_path / "demoted",
        dry_run_fixtures=True,
        now=NOW,
        router_drawdowns={"hl_carry": -0.35, "polymarket": -0.35},
    )
    allocation = demoted_run["capital_allocation"]
    assert "hl_carry" in allocation["demoted_sleeves"]
    assert "polymarket" in allocation["demoted_sleeves"]
    assert allocation["allocations_usd"]["hl_carry"] == 0.0
    assert allocation["allocations_usd"]["polymarket"] == 0.0

    # $0.0 passes through (no silent fallback to default constants).
    assert captured["hl"]["carry_notional_usd"] == 0.0
    assert captured["hl"]["hl_capital_usd"] == pytest.approx(
        allocation["allocations_usd"]["hl_tsmom"]
    )
    assert captured["hl"]["hl_tsmom_capital_usd"] == pytest.approx(
        allocation["allocations_usd"]["hl_tsmom"]
    )
    assert captured["pm"]["pm_equity_usd"] == 0.0
    assert captured["pm"]["pm_requested_notional_usd"] == 0.0

    # Zero new entries for demoted sleeves; surviving sleeve still trades.
    assert demoted_run["hl"]["carry_entries"] == 0
    assert demoted_run["pm"]["positions_opened"] == 0
    assert demoted_run["hl"]["tsmom_entries"] > 0
    assert demoted_run["hl"]["status"] == "ok"
    assert demoted_run["pm"]["status"] == "ok"
