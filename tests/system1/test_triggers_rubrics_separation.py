"""SPEC-W5-02 -- event triggers, 3-way rubrics, deterministic separation.

All 10 pinned test IDs from ``specs/WAVE-5-system1-tactical-rubric.md`` are
implemented here.  The module is 100% offline: every client/broker double is
in-memory and no ``src.system1`` file may import ``src.broker``/``OrderIntent``.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import config
from src.data import FeatureSnapshot
from src.fifo import FIFOInventory
from src.guardrails import RiskLimits, RiskState, RiskStateMachine
from src.intel.models import Entity
from src.intel.ontology import AmbiguousEntity
from src.portfolio_manager import PortfolioManager
from src.strategist import AllocationMatrix, TargetAllocation
from src.system1.rubrics import (
    ABSTAIN_MAX_PROB,
    DECISION_MIN_PROB,
    RUBRICS,
    RUBRIC_VERSION,
    RubricVerdict,
    SystemOneEntryGate,
    build_rubric_request,
    disambiguate_entity,
    evaluate_rubric,
    map_choice_decision,
    map_verdict_action,
)
from src.system1.triggers import (
    TRIGGER_VERSION,
    Trigger,
    TriggerCollectionResult,
    TriggerReason,
    collect_triggers,
)
from src.tactical_executor import TacticalExecutor
from tests.conftest import FakeBrokerPosition, MockBroker

NOW = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# deterministic, offline doubles
# ---------------------------------------------------------------------------


class _TelemetryBroker(MockBroker):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.open_order_count = 0
        self.api_error_rate = 0.0


class _ValidRegistry:
    def verify(self, required_roles) -> None:
        return None


class _Strategist:
    def __init__(self, matrix: AllocationMatrix) -> None:
        self._matrix = matrix
        self.model_registry = _ValidRegistry()

    def generate_allocation(self, *, as_of):
        return self._matrix


class _Store:
    """Intraday snapshot double with a real bid/ask book."""

    def build_intraday_snapshot(self, *, symbols, as_of, lookback_minutes):
        rows = {}
        half_spread = 5.0 / 2.0 / 10_000.0
        for symbol in symbols:
            rows[symbol] = {
                "last_price": 100.0,
                "bid": 100.0 * (1.0 - half_spread),
                "ask": 100.0 * (1.0 + half_spread),
                "quote_age_seconds": 0.0,
                "spread_bps": 5.0,
                "vwap_distance": 0.0,
                "order_flow_imbalance": 0.0,
                "volume_percentile": 0.5,
                "price_age_seconds": 0.0,
            }
        return FeatureSnapshot(
            frame=pd.DataFrame.from_dict(rows, orient="index"),
            as_of=as_of,
            horizon="intraday",
            lineage={},
        )


class _CountingClient:
    def __init__(self, probabilities: dict[str, float] | None = None, *, raises: bool = False) -> None:
        self.probabilities = probabilities or {"authentic": 0.8, "not_authentic": 0.1, "abstain": 0.1}
        self.raises = raises
        self.calls: list[object] = []

    def decide(self, request):
        self.calls.append(request)
        if self.raises:
            raise RuntimeError("offline transport failure")
        probabilities = dict(self.probabilities)
        return SimpleNamespace(
            choice=max(probabilities, key=probabilities.get),
            choice_probabilities=probabilities,
            model_id="perplexity/pplx-decider-v1.2-20261016",
        )


class _RoutingClient:
    """Returns rubric-specific probabilities keyed by ``request.question_key``."""

    def __init__(self, by_rubric: dict[str, dict[str, float]]) -> None:
        self.by_rubric = by_rubric
        self.calls: list[object] = []

    def decide(self, request):
        self.calls.append(request)
        probabilities = dict(self.by_rubric[request.question_key])
        return SimpleNamespace(
            choice=max(probabilities, key=probabilities.get),
            choice_probabilities=probabilities,
            model_id="perplexity/pplx-decider-v1.2-20261016",
        )


class _KillSwitch:
    def __init__(self, engaged: bool) -> None:
        self.engaged = engaged
        self.checks = 0

    def is_engaged(self) -> bool:
        self.checks += 1
        return self.engaged


class _FixedGate:
    def __init__(self, verdict: RubricVerdict | None) -> None:
        self.verdict = verdict
        self.calls: list[dict] = []

    def evaluate_entry(self, **kwargs):
        self.calls.append(kwargs)
        return self.verdict


class _ExplodingGate:
    def __init__(self) -> None:
        self.calls = 0

    def evaluate_entry(self, **kwargs):
        self.calls += 1
        raise AssertionError("system1_gate must never run when disabled")


def _verdict(
    action: str = "block_entry",
    *,
    rubric_id: str = "catalyst_authenticity",
    decision: str = "not_authentic",
    p_best: float = 0.80,
) -> RubricVerdict:
    return RubricVerdict(
        rubric_id=rubric_id,
        rubric_version=RUBRIC_VERSION,
        decision=decision,
        raw_choice=decision,
        probabilities={decision: p_best, "abstain": 1.0 - p_best},
        p_best=p_best,
        action=action,  # type: ignore[arg-type]
        resolved_entity_id=None,
        model_id="perplexity/pplx-decider-v1.2-20261016",
        event_id=None,
        reason=f"test:{decision}",
    )


def _submitted_intents(broker: MockBroker) -> list:
    """Submitted intents only: the broker's client order id is random per run."""
    return [intent for intent, _client_order_id in broker.submitted]


def _event(
    event_id: str,
    available_at: datetime,
    *,
    entity_ids: tuple[str, ...] = ("equity:US:AAA",),
    gate_passed: bool | None = True,
    **extra,
) -> SimpleNamespace:
    payload = {
        "event_id": event_id,
        "available_at": available_at,
        "entity_ids": entity_ids,
        "gate_passed": gate_passed,
    }
    payload.update(extra)
    return SimpleNamespace(**payload)


def _target(
    symbol: str = "AAA",
    *,
    target_weight: float = 0.10,
    expected_return: float | None = 0.05,
    horizon_days: int = 1,
) -> TargetAllocation:
    band = max(abs(target_weight) * 0.25, 0.005)
    return TargetAllocation(
        symbol=symbol,
        target_weight=target_weight,
        min_weight=target_weight - band,
        max_weight=target_weight + band,
        direction_bias="long" if target_weight > 0 else "flat",
        volatility_ceiling=0.12,
        rebalance_priority=abs(target_weight),
        horizon_days=horizon_days,
        as_of=NOW,
        expected_return=expected_return,
    )


def _alloc(rows: dict) -> AllocationMatrix:
    return AllocationMatrix(
        as_of=NOW,
        rows=rows,
        covariance_version="v",
        feature_snapshot_id="s",
        regime="risk_on",
    )


def _write_complete_curve(path: Path) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for hours_ago in (48, config.ROLLING_PNL_WINDOW_HOURS):
            handle.write(
                json.dumps({"ts": (NOW - timedelta(hours=hours_ago)).isoformat(), "equity": 1000.0})
                + "\n"
            )


def _run_entry(
    tmp_path: Path,
    *,
    gate: object | None = None,
    positions: list[FakeBrokerPosition] | None = None,
    target_weight: float = 0.10,
    expected_return: float | None = 0.05,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    broker = _TelemetryBroker(equity=1000.0)
    if positions:
        broker.set_positions(positions)
    pm = PortfolioManager(
        broker=broker,
        fifo_inventory=FIFOInventory(),
        state_path=str(tmp_path / "pstate.json"),
        orders_log_path=str(tmp_path / "orders.csv"),
        fills_log_path=str(tmp_path / "fills.csv"),
    )
    risk = RiskStateMachine(
        limits=RiskLimits.from_config(), state_path=str(tmp_path / "risk.json")
    )
    curve_path = tmp_path / "equity_curve.jsonl"
    _write_complete_curve(curve_path)
    matrix = _alloc({"AAA": _target(target_weight=target_weight, expected_return=expected_return)})
    executor = TacticalExecutor(
        strategist=_Strategist(matrix),
        portfolio_manager=pm,
        feature_store=_Store(),
        risk_machine=risk,
        broker=broker,
        equity_curve_path=str(curve_path),
        system1_gate=gate,
    )
    executor.build_risk_metrics(pm.snapshot(), [], now=NOW)
    decision = executor.risk_machine.permissions_for_state(RiskState.NORMAL)
    intent = executor.process_symbol(
        symbol="AAA", allocation=matrix, risk_decision=decision, now=NOW
    )
    return intent, broker, executor


# ---------------------------------------------------------------------------
# 1. Zero-event 24h simulation => zero triggers and zero calls
# ---------------------------------------------------------------------------


def test_zero_event_24h_simulation_produces_zero_triggers_and_zero_calls() -> None:
    last_run = NOW
    seen: set[str] = set()
    total_calls = 0
    for hour in range(24):
        now = NOW + timedelta(hours=hour + 1)
        result = collect_triggers(
            events=(),
            positions={},
            allocation=None,
            now=now,
            last_run=last_run,
            last_seen_event_ids=seen,
            candidate_edges=None,
        )
        assert isinstance(result, TriggerCollectionResult)
        assert result.triggers == ()
        assert result.dropped == ()
        assert set(result.counts_by_reason.values()) == {0}
        total_calls += len(result.triggers)
        last_run = now

    assert total_calls == 0

    client = _CountingClient()
    gate = SystemOneEntryGate(
        client=client,
        triggers_provider=lambda **context: TriggerCollectionResult((), (), {r.value: 0 for r in TriggerReason}),
    )
    verdict = gate.evaluate_entry(
        symbol="AAA",
        target=None,
        allocation=None,
        breakdown=None,
        now=NOW,
        current_weight=0.0,
        desired_delta_weight=0.10,
    )
    assert verdict is None
    assert client.calls == []

    # Without a trigger source the gate is INERT: a periodic executor entry
    # attempt can never become per-symbol model polling.
    inert_client = _CountingClient()
    inert_gate = SystemOneEntryGate(client=inert_client)
    inert = inert_gate.evaluate_entry(
        symbol="AAA",
        target=None,
        allocation=None,
        breakdown=None,
        now=NOW,
        current_weight=0.0,
        desired_delta_weight=0.10,
    )
    assert inert is None
    assert inert_client.calls == []


# ---------------------------------------------------------------------------
# 2. NEW_MATERIAL_EVENT dedupe + strict PIT window
# ---------------------------------------------------------------------------


def test_new_material_event_deduplication_and_pit_window() -> None:
    last_run = NOW - timedelta(hours=1)
    events = [
        _event("e-at-boundary", last_run),
        _event("e2", last_run + timedelta(seconds=1)),
        _event("e2", last_run + timedelta(seconds=2)),  # within-call duplicate id
        _event("e3-seen", NOW - timedelta(minutes=1), entity_ids=("equity:US:BBB",)),
        _event("e4-future", NOW + timedelta(seconds=1)),
        _event("e5-rejected", NOW - timedelta(minutes=2), gate_passed=False),
        _event(
            "e6-verdict-pass",
            NOW - timedelta(minutes=3),
            entity_ids=("equity:US:BBB",),
            gate_passed=None,
            verdict="PASS",
        ),
        _event("e7-unrelated", NOW - timedelta(minutes=4), entity_ids=("equity:US:ZZZ",)),
    ]
    result = collect_triggers(
        events=events,
        positions={"BBB": 0.10},
        candidate_edges={"AAA": (100.0, 10.0)},  # AAA candidate, far from threshold
        now=NOW,
        last_run=last_run,
        last_seen_event_ids={"e3-seen"},
    )
    material = [t for t in result.triggers if t.reason is TriggerReason.NEW_MATERIAL_EVENT]
    assert [(t.symbol, t.event_id) for t in material] == [
        ("AAA", "e2"),
        ("BBB", "e6-verdict-pass"),
    ]
    assert result.counts_by_reason[TriggerReason.NEW_MATERIAL_EVENT.value] == 2
    assert result.dropped == ()
    # Boundary is EXCLUSIVE: an event knowable exactly at last_run is stale.
    assert all(t.event_id != "e-at-boundary" for t in result.triggers)
    assert all(t.event_id != "e4-future" for t in result.triggers)
    assert all(t.event_id != "e5-rejected" for t in result.triggers)
    assert all(t.event_id != "e7-unrelated" for t in result.triggers)

    # The same window can be sourced from a PIT store instead of explicit events.
    class _PITStore:
        def __init__(self, rows):
            self.rows = tuple(rows)
            self.calls = []

        def events_as_of(self, as_of):
            self.calls.append(as_of)
            return tuple(row for row in self.rows if row.available_at <= as_of)

    store = _PITStore(events)
    from_store = collect_triggers(
        store=store,
        positions={"BBB": 0.10},
        candidate_edges={"AAA": (100.0, 10.0)},
        now=NOW,
        last_run=last_run,
        last_seen_event_ids={"e3-seen"},
    )
    assert from_store == result
    assert store.calls == [NOW]

    # ``last_run=None`` is the first-run case: everything knowable at ``now``.
    first_run = collect_triggers(
        events=[events[1]], positions={"AAA": 0.10}, now=NOW, last_run=None
    )
    assert [(t.symbol, t.event_id) for t in first_run.triggers] == [("AAA", "e2")]


# ---------------------------------------------------------------------------
# 3. CANDIDATE_THRESHOLD band + THESIS_INVALIDATION
# ---------------------------------------------------------------------------


def test_candidate_threshold_band_and_thesis_invalidation_triggers() -> None:
    contradictory = _event(
        "e-bad",
        NOW - timedelta(minutes=5),
        entity_ids=("equity:US:BBB",),
        tier=1,
        contradicts_thesis=True,
    )
    result = collect_triggers(
        events=[contradictory],
        positions={"BBB": 0.10, "FFF": -0.05},
        candidate_edges={
            "AAA": (100.0, 100.0),  # exact hurdle => inside band
            "BBB": (100.0, 50.0),  # 50bps away, band=10bps => outside
            "CCC": (0.10, 0.0),  # zero hurdle: |edge| <= 0.20 => inside
            "DDD": (0.50, 0.0),  # zero hurdle: outside
        },
        now=NOW,
        last_run=NOW - timedelta(hours=1),
        regime_flips={"BBB"},
        stop_breaches={"FFF"},
    )
    by_reason: dict[TriggerReason, list[Trigger]] = {}
    for trigger in result.triggers:
        by_reason.setdefault(trigger.reason, []).append(trigger)

    threshold_symbols = [t.symbol for t in by_reason[TriggerReason.CANDIDATE_THRESHOLD]]
    assert threshold_symbols == ["AAA", "CCC"]
    assert result.counts_by_reason[TriggerReason.CANDIDATE_THRESHOLD.value] == 2

    thesis = {t.symbol: t for t in by_reason[TriggerReason.THESIS_INVALIDATION]}
    assert set(thesis) == {"BBB", "FFF"}
    assert "regime_flip" in thesis["BBB"].detail["reasons"]
    assert "contradictory_tier1_event" in thesis["BBB"].detail["reasons"]
    assert thesis["BBB"].event_id == "e-bad"
    assert thesis["FFF"].detail["reasons"] == ("stop_breach",)
    # The same event is independently material (catalyst question) and
    # thesis-invalidating (thesis question): both triggers fire.
    material_bbb = [
        t for t in result.triggers
        if t.reason is TriggerReason.NEW_MATERIAL_EVENT and t.symbol == "BBB"
    ]
    assert len(material_bbb) == 1
    assert material_bbb[0].event_id == "e-bad"
    assert result.counts_by_reason[TriggerReason.NEW_MATERIAL_EVENT.value] == 1
    assert result.counts_by_reason[TriggerReason.THESIS_INVALIDATION.value] == 2


# ---------------------------------------------------------------------------
# 4. Rate caps: rolling symbol-hour and UTC-day
# ---------------------------------------------------------------------------


def test_trigger_rate_caps_per_symbol_hour_and_per_day() -> None:
    manual = [
        Trigger(TriggerReason.MANUAL, "AAA", None, {"n": 1}),
        Trigger(TriggerReason.MANUAL, "BBB", None, {"n": 2}),
        Trigger(TriggerReason.MANUAL, "CCC", None, {"n": 3}),
        Trigger(TriggerReason.MANUAL, "DDD", None, {"n": 4}),
        Trigger(TriggerReason.MANUAL, "EEE", None, {"n": 5}),
    ]
    result = collect_triggers(
        events=(),
        now=NOW,
        manual_triggers=manual,
        recent_call_timestamps={
            "AAA": (NOW - timedelta(minutes=10),),  # inside hour => AAA capped
            "BBB": (NOW - timedelta(hours=2),),  # outside hour, inside UTC day
        },
        max_calls_per_symbol_per_hour=1,
        max_calls_per_day=4,
    )
    assert [t.symbol for t in result.triggers] == ["BBB", "CCC"]
    assert result.counts_by_reason[TriggerReason.MANUAL.value] == 2
    reasons = [(trigger.symbol, reason) for trigger, reason in result.dropped]
    assert reasons == [
        ("AAA", "rate_cap_symbol_hour"),
        ("DDD", "rate_cap_daily"),
        ("EEE", "rate_cap_daily"),
    ]

    # Two triggers for the same symbol in one call consume the same cap.
    same_symbol = collect_triggers(
        events=(),
        now=NOW,
        manual_triggers=[
            Trigger(TriggerReason.MANUAL, "AAA", None, {"n": 1}),
            Trigger(TriggerReason.MANUAL, "AAA", None, {"n": 2}),
        ],
        max_calls_per_symbol_per_hour=1,
        max_calls_per_day=10,
    )
    assert [t.detail["n"] for t in same_symbol.triggers] == [1]
    assert [(t.detail["n"], reason) for t, reason in same_symbol.dropped] == [
        (2, "rate_cap_symbol_hour")
    ]


# ---------------------------------------------------------------------------
# 5. 3-way decision margins, abstain boundaries, request shape
# ---------------------------------------------------------------------------


def test_rubric_three_way_decision_margins_and_abstain_boundaries() -> None:
    assert TRIGGER_VERSION == "1.0.0"
    assert RUBRIC_VERSION == "1.0.0"
    assert DECISION_MIN_PROB == 0.60
    assert ABSTAIN_MAX_PROB == 0.25
    assert set(RUBRICS) == {
        "catalyst_authenticity",
        "macro_regime_alignment",
        "thesis_integrity",
        "entity_disambiguation",
    }
    for rubric_id, rubric in RUBRICS.items():
        assert len(rubric["choices"]) == 3, rubric_id
        assert set(rubric["criteria"]) == set(rubric["choices"])
        assert all(str(description).strip() for description in rubric["criteria"].values())

    assert map_choice_decision(
        "catalyst_authenticity",
        {"authentic": 0.70, "not_authentic": 0.10, "abstain": 0.20},
    ) == ("authentic", pytest.approx(0.70))
    # Inclusive boundaries: exactly 0.60 best and exactly 0.25 abstain pass.
    assert map_choice_decision(
        "catalyst_authenticity",
        {"authentic": 0.60, "not_authentic": 0.15, "abstain": 0.25},
    )[0] == "authentic"
    # Best is abstain.
    assert map_choice_decision(
        "catalyst_authenticity",
        {"authentic": 0.35, "not_authentic": 0.25, "abstain": 0.40},
    )[0] == "abstain"
    # Best is a real label but below the decision floor.
    assert map_choice_decision(
        "catalyst_authenticity",
        {"authentic": 0.59, "not_authentic": 0.21, "abstain": 0.20},
    )[0] == "abstain"
    # Abstain probability above the cap.
    assert map_choice_decision(
        "catalyst_authenticity",
        {"authentic": 0.60, "not_authentic": 0.14, "abstain": 0.26},
    )[0] == "abstain"
    # Malformed probabilities fail closed.
    assert map_choice_decision(
        "catalyst_authenticity", {"authentic": 0.90, "not_authentic": 0.10}
    ) == ("abstain", 0.0)
    assert map_choice_decision(
        "catalyst_authenticity",
        {"authentic": 1.2, "not_authentic": -0.1, "abstain": -0.1},
    ) == ("abstain", 0.0)

    state = {
        "event_id": "evt-1",
        "source_url": "https://example.invalid/8k",
        "event_time": NOW - timedelta(minutes=2),
        "available_at": NOW - timedelta(minutes=1),
    }
    request = build_rubric_request("catalyst_authenticity", state)
    assert request.question_key == "catalyst_authenticity"
    assert request.model_id == "~perplexity/pplx-decider-latest"
    assert request.choices == ("authentic", "not_authentic", "abstain")
    assert len(request.criteria) == 3
    assert all(isinstance(line, str) for line in request.state)
    assert request.metadata["rubric_version"] == RUBRIC_VERSION


# ---------------------------------------------------------------------------
# 6. Veto action mapping + catalyst evidence fail-closed
# ---------------------------------------------------------------------------


def test_rubric_veto_action_mapping_and_missing_catalyst_evidence_fails_closed() -> None:
    assert map_verdict_action("catalyst_authenticity", "not_authentic") == "block_entry"
    assert map_verdict_action("macro_regime_alignment", "misaligned") == "block_entry"
    assert map_verdict_action("thesis_integrity", "broken") == "recommend_exit"
    assert map_verdict_action("catalyst_authenticity", "abstain") == "abstain"
    assert map_verdict_action("catalyst_authenticity", "authentic") == "allow"
    assert map_verdict_action("macro_regime_alignment", "aligned") == "allow"
    assert map_verdict_action("thesis_integrity", "intact") == "allow"
    assert map_verdict_action("entity_disambiguation", "entity_a") == "resolve_entity"
    assert map_verdict_action("entity_disambiguation", "entity_b") == "resolve_entity"
    assert map_verdict_action("unknown", "whatever") == "abstain"

    client = _CountingClient()
    missing = evaluate_rubric("catalyst_authenticity", {"event_id": "evt"}, client=client)
    assert missing.action == "abstain"
    assert missing.decision == "abstain"
    assert missing.reason.startswith("missing_evidence:")
    assert client.calls == []

    complete = {
        "event_id": "evt-1",
        "source_url": "https://example.invalid/8k",
        "event_time": NOW - timedelta(minutes=2),
        "available_at": NOW - timedelta(minutes=1),
    }
    authentic_client = _CountingClient(
        {"authentic": 0.80, "not_authentic": 0.10, "abstain": 0.10}
    )
    authentic = evaluate_rubric("catalyst_authenticity", complete, client=authentic_client)
    assert (authentic.decision, authentic.action) == ("authentic", "allow")

    veto_client = _CountingClient(
        {"authentic": 0.10, "not_authentic": 0.80, "abstain": 0.10}
    )
    veto = evaluate_rubric("catalyst_authenticity", complete, client=veto_client)
    assert (veto.decision, veto.action) == ("not_authentic", "block_entry")

    error_client = _CountingClient(raises=True)
    failed = evaluate_rubric("catalyst_authenticity", complete, client=error_client)
    assert failed.action == "abstain"
    assert failed.reason.startswith("client_error:")

    engaged = _KillSwitch(True)
    engaged_client = _CountingClient()
    killed = evaluate_rubric(
        "catalyst_authenticity", complete, client=engaged_client, kill_switch=engaged
    )
    assert killed.action == "abstain"
    assert killed.reason == "kill_switch"
    assert engaged.checks >= 1
    assert engaged_client.calls == []
    # Kill switch is checked FIRST, even before catalyst evidence validation.
    killed_missing = evaluate_rubric(
        "catalyst_authenticity", {}, client=engaged_client, kill_switch=engaged
    )
    assert killed_missing.reason == "kill_switch"
    assert engaged_client.calls == []

    # The thin entry gate evaluates BOTH applicable entry rubrics and returns
    # an allow only when neither vetoes; catalyst evidence comes from the trigger.
    trigger = Trigger(
        TriggerReason.NEW_MATERIAL_EVENT,
        "AAA",
        "evt-1",
        {
            "source_url": "https://example.invalid/8k",
            "event_time": NOW - timedelta(minutes=2),
            "available_at": NOW - timedelta(minutes=1),
        },
    )
    target = SimpleNamespace(target_weight=0.10, horizon_days=1, expected_return=0.05)
    allocation = SimpleNamespace(regime="risk_on")
    routing = _RoutingClient({
        "catalyst_authenticity": {"authentic": 0.80, "not_authentic": 0.10, "abstain": 0.10},
        "macro_regime_alignment": {"aligned": 0.80, "misaligned": 0.10, "abstain": 0.10},
    })
    gate = SystemOneEntryGate(client=routing, triggers_provider=lambda **context: (trigger,))
    allowed = gate.evaluate_entry(
        symbol="AAA",
        target=target,
        allocation=allocation,
        breakdown=None,
        now=NOW,
        current_weight=0.0,
        desired_delta_weight=0.10,
    )
    assert allowed is not None and allowed.action == "allow"
    assert [request.question_key for request in routing.calls] == [
        "catalyst_authenticity",
        "macro_regime_alignment",
    ]

    veto_routing = _RoutingClient({
        "catalyst_authenticity": {"authentic": 0.10, "not_authentic": 0.80, "abstain": 0.10},
        "macro_regime_alignment": {"aligned": 0.80, "misaligned": 0.10, "abstain": 0.10},
    })
    veto_gate = SystemOneEntryGate(
        client=veto_routing, triggers_provider=lambda **context: (trigger,)
    )
    vetoed = veto_gate.evaluate_entry(
        symbol="AAA",
        target=target,
        allocation=allocation,
        breakdown=None,
        now=NOW,
        current_weight=0.0,
        desired_delta_weight=0.10,
    )
    assert vetoed is not None
    assert vetoed.action == "block_entry"
    assert vetoed.rubric_id == "catalyst_authenticity"

    # A client failure inside the gate degrades to abstain, never raises.
    error_gate = SystemOneEntryGate(
        client=_CountingClient(raises=True),
        triggers_provider=lambda **context: (trigger,),
    )
    degraded = error_gate.evaluate_entry(
        symbol="AAA",
        target=target,
        allocation=allocation,
        breakdown=None,
        now=NOW,
        current_weight=0.0,
        desired_delta_weight=0.10,
    )
    assert degraded is not None and degraded.action == "abstain"


# ---------------------------------------------------------------------------
# 7. Entity disambiguation seam: caching + fail closed
# ---------------------------------------------------------------------------


def _entities() -> tuple[Entity, Entity]:
    return (
        Entity(
            entity_id="equity:US:PSQH",
            ticker="PSQH",
            legal_name="PSQ Holdings, Inc.",
            aliases=("PSQ Holdings",),
            cik="0001847064",
            alpaca_asset_name=None,
            asset_class="equity",
        ),
        Entity(
            entity_id="etf:US:SH",
            ticker="SH",
            legal_name="ProShares Short S&P500",
            aliases=(),
            cik="0001174610",
            alpaca_asset_name=None,
            asset_class="etf",
        ),
    )


def test_entity_disambiguation_seam_caching_and_fail_closed() -> None:
    first, second = _entities()
    ambiguous = AmbiguousEntity("SH", candidates=(first, second))
    assert len(ambiguous.candidates) == 2

    client = _CountingClient({"entity_a": 0.10, "entity_b": 0.80, "abstain": 0.10})
    cache: dict = {}
    verdict = disambiguate_entity(
        "SH", ambiguous.candidates, client=client, event_id="evt-ambiguous", cache=cache
    )
    assert verdict.action == "resolve_entity"
    # Candidates are sorted by entity_id: equity:US:PSQH is A, etf:US:SH is B.
    assert verdict.resolved_entity_id == "etf:US:SH"
    assert verdict.event_id == "evt-ambiguous"
    assert len(client.calls) == 1

    cached = disambiguate_entity(
        "SH", ambiguous.candidates, client=client, event_id="evt-ambiguous", cache=cache
    )
    assert cached == verdict
    assert len(client.calls) == 1  # cache hit: zero additional model calls

    low_confidence = disambiguate_entity(
        "SH",
        ambiguous.candidates,
        client=_CountingClient({"entity_a": 0.40, "entity_b": 0.35, "abstain": 0.25}),
    )
    assert low_confidence.action == "abstain"
    assert low_confidence.resolved_entity_id is None

    empty_client = _CountingClient()
    empty = disambiguate_entity("SH", (), client=empty_client)
    assert empty.action == "abstain" and empty.resolved_entity_id is None
    assert empty_client.calls == []

    too_many_client = _CountingClient()
    too_many = disambiguate_entity("SH", (first, second, first), client=too_many_client)
    assert too_many.action == "abstain" and too_many.resolved_entity_id is None
    assert too_many_client.calls == []

    killed_client = _CountingClient()
    killed = disambiguate_entity(
        "SH", (first,), client=killed_client, kill_switch=_KillSwitch(True)
    )
    assert killed.action == "abstain" and killed.reason == "kill_switch"
    assert killed_client.calls == []

    error = disambiguate_entity("SH", (first,), client=_CountingClient(raises=True))
    assert error.action == "abstain" and error.resolved_entity_id is None
    assert error.reason.startswith("client_error:")


# ---------------------------------------------------------------------------
# 8. AST guard: src/system1 never imports broker / OrderIntent
# ---------------------------------------------------------------------------


def test_ast_guard_system1_never_imports_broker_or_order_intent() -> None:
    system1_dir = PROJECT_ROOT / "src" / "system1"
    files = sorted(system1_dir.glob("*.py"))
    assert files, "src/system1 must contain the SPEC-W5-02 modules"

    violations: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "src.broker" or alias.name.startswith("src.broker."):
                        violations.append(f"{path.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                # Resolve relative imports inside ``src.system1``: level 1 is
                # ``src.system1``, level 2 is ``src``.
                if node.level:
                    base = ["src", "system1"][: max(2 - (node.level - 1), 0)]
                    module = ".".join(filter(None, base + ([module] if module else [])))
                if module == "src.broker" or module.startswith("src.broker."):
                    violations.append(f"{path.name}: from {module}")
                for alias in node.names:
                    if alias.name == "OrderIntent" or alias.asname == "OrderIntent":
                        violations.append(f"{path.name}: imports OrderIntent")
                    target = f"{module}.{alias.name}" if module else alias.name
                    if target == "src.broker" or target.startswith("src.broker."):
                        violations.append(f"{path.name}: imports {target}")
            elif isinstance(node, ast.Name) and node.id == "OrderIntent":
                violations.append(f"{path.name}: uses OrderIntent")
    assert violations == [], violations


# ---------------------------------------------------------------------------
# 9. Executor byte-identical when System 1 is disabled or killed
# ---------------------------------------------------------------------------


def test_tactical_executor_byte_identical_when_system1_disabled_or_killed(
    tmp_path, monkeypatch
) -> None:
    baseline, baseline_broker, baseline_executor = _run_entry(tmp_path / "baseline")
    assert baseline is not None

    monkeypatch.setattr(config, "SYSTEM1_ENABLED", False, raising=False)
    exploding = _ExplodingGate()
    disabled, disabled_broker, disabled_executor = _run_entry(
        tmp_path / "disabled", gate=exploding
    )
    assert disabled == baseline
    assert exploding.calls == 0
    assert _submitted_intents(disabled_broker) == _submitted_intents(baseline_broker)
    assert (
        disabled_executor._last_edge_breakdown["AAA"].to_dict()
        == baseline_executor._last_edge_breakdown["AAA"].to_dict()
    )

    monkeypatch.setattr(config, "SYSTEM1_ENABLED", True, raising=False)
    client = _CountingClient()
    kill_switch = _KillSwitch(True)
    trigger = Trigger(TriggerReason.CANDIDATE_THRESHOLD, "AAA", None, {})
    killed_gate = SystemOneEntryGate(
        client=client,
        kill_switch=kill_switch,
        triggers_provider=lambda **context: (trigger,),
    )
    killed, killed_broker, killed_executor = _run_entry(
        tmp_path / "killed", gate=killed_gate
    )
    assert killed == baseline
    assert kill_switch.checks >= 1  # the gate WAS reached, and killed on sight
    assert client.calls == []  # killed gate makes ZERO model calls
    assert _submitted_intents(killed_broker) == _submitted_intents(baseline_broker)
    assert (
        killed_executor._last_edge_breakdown["AAA"].to_dict()
        == baseline_executor._last_edge_breakdown["AAA"].to_dict()
    )


# ---------------------------------------------------------------------------
# 10. Veto blocks entry; pricing and exits are untouched
# ---------------------------------------------------------------------------


def test_tactical_executor_system1_veto_blocks_entry_without_changing_pricing_or_exits(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(config, "SYSTEM1_ENABLED", True, raising=False)

    baseline, baseline_broker, baseline_executor = _run_entry(tmp_path / "baseline")
    assert baseline is not None
    assert baseline.order_style == "limit" and baseline.limit_price is not None
    baseline_breakdown = baseline_executor._last_edge_breakdown["AAA"]

    veto_gate = _FixedGate(_verdict("block_entry"))
    vetoed, veto_broker, veto_executor = _run_entry(tmp_path / "veto", gate=veto_gate)
    assert vetoed is None
    assert len(veto_gate.calls) == 1
    assert veto_broker.submitted == []
    refused = veto_executor._last_edge_breakdown["AAA"]
    assert refused.allowed is False
    assert any(reason.startswith("system1_veto:catalyst_authenticity") for reason in refused.reasons)
    # Veto is additive only: every pricing/cost field is byte-identical.
    assert refused.limit_price_buy == baseline_breakdown.limit_price_buy
    assert refused.limit_price_sell == baseline_breakdown.limit_price_sell
    assert refused.all_in_cost_bps == baseline_breakdown.all_in_cost_bps
    assert refused.net_edge_bps == baseline_breakdown.net_edge_bps
    assert refused.order_style == baseline_breakdown.order_style
    output = capsys.readouterr().out
    assert "[executor] skip entry AAA: system1_veto catalyst_authenticity" in output

    # A non-veto verdict leaves the exact same entry intent (price/size/shape).
    allow_gate = _FixedGate(_verdict("allow", decision="authentic", p_best=0.80))
    allowed, allowed_broker, _ = _run_entry(tmp_path / "allowed", gate=allow_gate)
    assert allowed == baseline
    assert len(allow_gate.calls) == 1
    assert _submitted_intents(allowed_broker) == _submitted_intents(baseline_broker)

    # Exits are never presented to the gate and remain identical.
    held = [FakeBrokerPosition(symbol="AAA", qty=1.0, market_value=100.0)]
    exit_baseline, _, _ = _run_entry(
        tmp_path / "exit-baseline", positions=held, target_weight=0.0
    )
    exit_gate = _FixedGate(_verdict("block_entry"))
    exit_gated, exit_broker, _ = _run_entry(
        tmp_path / "exit-gated", gate=exit_gate, positions=held, target_weight=0.0
    )
    assert exit_gated is not None
    assert exit_gated == exit_baseline
    assert exit_gated.reduce_only is True
    assert exit_gated.order_style == "market" and exit_gated.limit_price is None
    assert exit_gate.calls == []  # reductions never reach System 1
    assert len(exit_broker.submitted) == 1

    # A vetoed SIDE FLIP still de-risks the old position to flat. The short
    # leg needs its own passing directional edge, otherwise the deterministic
    # entry gate refuses it before the System 1 hook is reached.
    flip_gate = _FixedGate(_verdict("block_entry"))
    flipped, flip_broker, _ = _run_entry(
        tmp_path / "flip",
        gate=flip_gate,
        positions=held,
        target_weight=-0.10,
        expected_return=-0.05,
    )
    assert flipped is not None
    assert len(flip_gate.calls) == 1
    assert flipped.side == "sell"
    assert flipped.reduce_only is True
    assert flipped.order_style == "market" and flipped.limit_price is None
    # The old long is de-risked toward flat, never flipped into a new short.
    # Per-order sizing remains the deterministic MAX_POSITION_SIZE cap.
    assert 0.0 <= flipped.target_weight_after < 0.10
    assert len(flip_broker.submitted) == 1
